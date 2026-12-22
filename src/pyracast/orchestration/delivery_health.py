import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache, reduce
from operator import or_
from typing import Any, Literal

from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Count,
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
from django.db.models.functions import Coalesce, Greatest, Least
from django.db.models.lookups import LessThan
from django.db.models.sql.compiler import SQLCompiler
from psycopg import sql
from psycopg.types.json import Jsonb

from pyracast.accounts.models import OutboundMailStatus
from pyracast.background.broker import QueueState, queue_states
from pyracast.background.deadlines import HEARTBEAT_LAG, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable, holding
from pyracast.background.retry_policy import MAIL
from pyracast.epias import kgup_day_bounds
from pyracast.forecast_method.contract import Member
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
from pyracast.mail.errors import SENDER_FAILURES
from pyracast.metering import jobs as metering_jobs
from pyracast.metering.collection_models import ANSWERED
from pyracast.metering.market_calendar import PRICE_ALARM, newest_priced_day
from pyracast.metering.market_prices import missing_price_condition
from pyracast.metering.market_priority import watched_price_feeds
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    MeterRequirement,
    OfficialIncident,
)
from pyracast.metering.requirements import open_meter_incidents
from pyracast.metering.status import (
    regions_with_capacity_refused_official_schedules,
    regions_with_changed_market_responses,
)
from pyracast.method_forecasts.assemble import slot_day
from pyracast.method_forecasts.background_admission import (
    PRODUCTION_IMPORT_WAITING,
    actionable_production_import,
)
from pyracast.method_forecasts.fetching import RunOutcome
from pyracast.method_forecasts.forecast_update_reconcile import overdue_forecast_update_region_ids
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.grid_cells import grid_change_queryset, open_grid_change_condition
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.outage_reference_runtime import current_unresolved_references
from pyracast.method_forecasts.readiness import not_forecast_yet_region_ids
from pyracast.method_forecasts.scheduler import (
    LATE_MORNINGS_DAYS,
    late_morning_counts,
    missing_tomorrow_reference,
    regions_missing_shadow_issue,
    regions_missing_tomorrow,
    unreadable_weather,
)
from pyracast.method_forecasts.slots import WAITING as METHOD_WAITING
from pyracast.method_forecasts.slots import due_slot_jobs, issuable
from pyracast.method_forecasts.status import regions_with_weather_key_refusal
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import (
    attention_conditions,
    weather_counts,
)
from pyracast.notifications import outbox
from pyracast.notifications.mail_queue import scoped_mail
from pyracast.notifications.models import (
    PAUSED_DELIVERY_ERRORS,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.operations import invalid_recipient_region_ids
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
    QUALIFIED_ZONES,
    QUIET_AFTER,
    QUIET_BEFORE,
    morning_of,
    window_checks,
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


@dataclass(frozen=True)
class _CompileWindow(Window):
    invalid_recipient_ids: tuple[int, ...]
    waiting_step_ids: tuple[int, ...]
    shadow_missing_ids: tuple[int, ...]
    outage_unresolved_ids: tuple[int, ...]
    overdue_forecast_update_ids: tuple[int, ...]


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
    # Fixed-shape array binding keeps the compiled SQL independent of ID cardinality.
    return Q(_InBigIntArray(F("pk"), ids))


def _invalid_recipients(window: Window) -> Q:
    ids = (
        window.invalid_recipient_ids
        if isinstance(window, _CompileWindow)
        else invalid_recipient_region_ids()
    )
    return _regions(ids)


def _steps_waiting(window: Window) -> Q:
    ids = (
        window.waiting_step_ids
        if isinstance(window, _CompileWindow)
        else waiting.waiting_steps(window.now).keys()
    )
    return _regions(ids)


def _delayed_shadow_updates(window: Window) -> Q:
    ids = (
        window.shadow_missing_ids
        if isinstance(window, _CompileWindow)
        else regions_missing_shadow_issue(window.now)
    )
    return _regions(ids)


def _outage_reference_unresolved(window: Window) -> Q:
    ids = (
        window.outage_unresolved_ids
        if isinstance(window, _CompileWindow)
        else current_unresolved_references().keys()
    )
    return _regions(ids)


def _overdue_forecast_updates(window: Window) -> Q:
    ids = (
        window.overdue_forecast_update_ids
        if isinstance(window, _CompileWindow)
        else overdue_forecast_update_region_ids(window.now)
    )
    return _regions(ids)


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


def _meter_identity_contradictions(_window: Window) -> Q:
    return Q(
        Exists(unresolved_contradictions().filter(connection__plant__region_id=OuterRef("pk")))
    )


CHECKS: tuple[Check, ...] = (
    Check("meter_identity_contradictions", "plants", _meter_identity_contradictions),
    Check(
        "invalid_reminder_recipients",
        "plants",
        _invalid_recipients,
    ),
    Check(
        "tomorrow_missing",
        "plants",
        lambda window: Q(pk__in=regions_missing_tomorrow(window.now)),
    ),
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
        lambda w: Q(background=False, status="pending", available_at__lt=w.cutoff),
    ),
    Check(
        "interrupted_market_acquisitions",
        "market_acquisitions",
        lambda w: claimable("running", w.now),
    ),
    Check(
        "missing_market_prices",
        "market_prices",
        lambda w: missing_price_condition(
            newest_priced_day(w.now, PRICE_ALARM), watched_since=w.cutoff
        ),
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
                status__in=(NotificationDeliveryStatus.RETRY, NotificationDeliveryStatus.SENDING),
                attempts__gte=MAIL.max_attempts,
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
    Check(
        "overdue_metering",
        "metering",
        lambda window: Q(
            Q(requirement__isnull=True) | Q(requirement__status__in=ANSWERED),
            background=False,
            status__in=metering_jobs.WAITING,
            available_at__lt=window.cutoff,
        ),
    ),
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
        _delayed_shadow_updates,
        alarm=False,
    ),
    Check(
        "outage_reference_unresolved",
        "plants",
        _outage_reference_unresolved,
        alarm=False,
    ),
    Check(
        "overdue_forecast_updates",
        "plants",
        _overdue_forecast_updates,
        alarm=True,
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
_UNREADABLE_OUTCOMES = (
    RunOutcome.COMPLETE,
    RunOutcome.HELD,
    RunOutcome.PARTIAL,
    RunOutcome.PERMANENT_GAP,
    RunOutcome.EMPTY,
    RunOutcome.INVALID,
)
_SENTINEL_BASE_DATE = date(1901, 1, 1)
_SENTINEL_YEAR_RE = re.compile(r"\b190[0-9]-|\b1910-")
_ALT_SENTINEL_HOUR = 1
_ALT_SENTINEL_MINUTE = 34


@dataclass(frozen=True, slots=True)
class _RuntimeInputs:
    window: Window
    invalid_recipient_ids: list[int]
    waiting_step_ids: list[int]
    shadow_missing_ids: list[int]
    outage_unresolved_ids: list[int]
    overdue_forecast_update_ids: list[int]
    tomorrow_reference: datetime
    tomorrow_days: Mapping[str, date]
    late_morning_slots: tuple[datetime, ...]
    unreadable_reference: datetime
    unreadable_window_end: datetime
    unreadable_gates: Mapping[tuple[str, str], Jsonb]


type _ParamResolver = Callable[[_RuntimeInputs], Any]


def _runtime_inputs(
    window: Window,
    invalid_recipient_ids: Collection[int],
    waiting_step_ids: Collection[int],
    shadow_missing_ids: Collection[int],
    outage_unresolved_ids: Collection[int],
    overdue_forecast_update_ids: Collection[int],
) -> _RuntimeInputs:
    tomorrow_ref = missing_tomorrow_reference(window.now)
    tomorrow_days = {
        zone: slot_day(tomorrow_ref, zone) + timedelta(days=1) for zone in QUALIFIED_ZONES
    }
    morning_ref = morning_of(window.now)
    late_slots = tuple(morning_ref - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    unreadable_ref = (
        morning_ref - timedelta(days=1)
        if window_checks(morning_ref)[-1] > window.now
        else morning_ref
    )
    unreadable_end = window_checks(unreadable_ref)[-1]
    unreadable_gates = {
        (member.value, outcome.value): Jsonb(
            [
                {
                    "member": member.value,
                    "run": gate_run(member, unreadable_ref).isoformat(),
                    "outcome": outcome.value,
                }
            ]
        )
        for member in Member
        for outcome in _UNREADABLE_OUTCOMES
    }
    return _RuntimeInputs(
        window=window,
        invalid_recipient_ids=list(invalid_recipient_ids),
        waiting_step_ids=list(waiting_step_ids),
        shadow_missing_ids=list(shadow_missing_ids),
        outage_unresolved_ids=list(outage_unresolved_ids),
        overdue_forecast_update_ids=list(overdue_forecast_update_ids),
        tomorrow_reference=tomorrow_ref,
        tomorrow_days=tomorrow_days,
        late_morning_slots=late_slots,
        unreadable_reference=unreadable_ref,
        unreadable_window_end=unreadable_end,
        unreadable_gates=unreadable_gates,
    )


def _param_key(value: object) -> tuple[object, ...]:
    if isinstance(value, Jsonb):
        return ("jsonb", json.dumps(value.obj, sort_keys=True))
    if isinstance(value, list):
        return ("list", tuple(value))
    return (type(value), value)


def _build_sentinel_map(
    derivations: Sequence[tuple[object, tuple[str, _ParamResolver]]],
) -> dict[tuple[object, ...], tuple[str, _ParamResolver]]:
    mapping: dict[tuple[object, ...], tuple[str, _ParamResolver]] = {}
    for sentinel_value, slot in derivations:
        key = _param_key(sentinel_value)
        if key in mapping:
            raise RuntimeError(f"Ambiguous delivery health sentinel parameter: {sentinel_value!r}")
        mapping[key] = slot
    return mapping


def _assert_no_leaked_sentinel(value: object) -> None:
    if isinstance(value, datetime | date) and 1900 <= value.year <= 1910:
        raise RuntimeError(f"Unmapped sentinel date/datetime leaked into query: {value!r}")
    if isinstance(value, Jsonb):
        rendered = json.dumps(value.obj)
        if _SENTINEL_YEAR_RE.search(rendered):
            raise RuntimeError(f"Unmapped sentinel JSON leaked into query: {rendered}")
    elif isinstance(value, str) and _SENTINEL_YEAR_RE.search(value):
        raise RuntimeError(f"Unmapped sentinel string leaked into query: {value!r}")
    elif isinstance(value, list) and any(
        isinstance(item, int) and not isinstance(item, bool) and item <= -1000 for item in value
    ):
        raise RuntimeError(f"Unmapped sentinel ID list leaked into query: {value!r}")
    elif isinstance(value, int) and not isinstance(value, bool) and value <= -1000:
        raise RuntimeError(f"Unmapped sentinel integer leaked into query: {value!r}")


def _assert_all_expected_slots_matched(expected: set[str], matched: set[str]) -> None:
    missing = expected - matched
    if missing:
        raise RuntimeError(f"Missing expected delivery health sentinel slots: {sorted(missing)}")


def _sentinel_window(index: int, *, hour: int = 12, minute: int = 34) -> _CompileWindow:
    base = _SENTINEL_BASE_DATE + timedelta(days=30 * index)
    now = datetime(base.year, base.month, base.day, hour, minute, 56, tzinfo=UTC) + timedelta(
        minutes=index
    )
    lag = timedelta(hours=3, minutes=17 + index)
    return _CompileWindow(
        now,
        lag,
        (-1000 - 5 * index - 1,),
        (-1000 - 5 * index - 2,),
        (-1000 - 5 * index - 3,),
        (-1000 - 5 * index - 4,),
        (-1000 - 5 * index - 5,),
    )


def _prices_expected_from(now: datetime) -> datetime:
    return kgup_day_bounds(newest_priced_day(now, PRICE_ALARM))[0]


def _tomorrow_day_resolver(zone: str) -> _ParamResolver:
    return lambda inputs: inputs.tomorrow_days[zone]


def _late_morning_slot_resolver(offset: int) -> _ParamResolver:
    return lambda inputs: inputs.late_morning_slots[offset]


def _unreadable_gate_resolver(pair: tuple[str, str]) -> _ParamResolver:
    return lambda inputs: inputs.unreadable_gates[pair]


def _check_sentinel_derivations(
    item: Check, window: _CompileWindow
) -> list[tuple[object, tuple[str, _ParamResolver]]]:
    derivations: list[tuple[object, tuple[str, _ParamResolver]]] = [
        (window.now, ("now", lambda r: r.window.now)),
        (window.cutoff, ("cutoff", lambda r: r.window.cutoff)),
        (window.recent, ("recent", lambda r: r.window.recent)),
        (
            window.now - STALE_FORECAST_AFTER,
            ("stale_before", lambda r: r.window.now - STALE_FORECAST_AFTER),
        ),
        (
            list(window.invalid_recipient_ids),
            ("invalid_recipient_ids", lambda r: r.invalid_recipient_ids),
        ),
        (
            list(window.waiting_step_ids),
            ("waiting_step_ids", lambda r: r.waiting_step_ids),
        ),
        (
            list(window.shadow_missing_ids),
            ("shadow_missing_ids", lambda r: r.shadow_missing_ids),
        ),
        (
            list(window.outage_unresolved_ids),
            ("outage_unresolved_ids", lambda r: r.outage_unresolved_ids),
        ),
        (
            list(window.overdue_forecast_update_ids),
            ("overdue_forecast_update_ids", lambda r: r.overdue_forecast_update_ids),
        ),
    ]
    if item.key == "tomorrow_missing":
        ref = missing_tomorrow_reference(window.now)
        derivations.append((ref, ("tomorrow_reference", lambda r: r.tomorrow_reference)))
        for zone in QUALIFIED_ZONES:
            day = slot_day(ref, zone) + timedelta(days=1)
            derivations.append((day, (f"tomorrow_day:{zone}", _tomorrow_day_resolver(zone))))
    elif item.key == "morning_weather_late":
        morning_ref = morning_of(window.now)
        for offset in range(LATE_MORNINGS_DAYS):
            slot_time = morning_ref - timedelta(days=offset)
            derivations.append(
                (slot_time, (f"late_morning_slot:{offset}", _late_morning_slot_resolver(offset)))
            )
    elif item.key == "weather_unreadable":
        morning_ref = morning_of(window.now)
        ref = (
            morning_ref - timedelta(days=1)
            if window_checks(morning_ref)[-1] > window.now
            else morning_ref
        )
        end = window_checks(ref)[-1]
        derivations.append((ref, ("unreadable_reference", lambda r: r.unreadable_reference)))
        derivations.append((end, ("unreadable_window_end", lambda r: r.unreadable_window_end)))
        for member in Member:
            run_iso = gate_run(member, ref).isoformat()
            for outcome in _UNREADABLE_OUTCOMES:
                key_pair = (member.value, outcome.value)
                payload = Jsonb(
                    [{"member": member.value, "run": run_iso, "outcome": outcome.value}]
                )
                derivations.append(
                    (
                        payload,
                        (
                            f"unreadable_gate:{member.value}:{outcome.value}",
                            _unreadable_gate_resolver(key_pair),
                        ),
                    )
                )
    elif item.key == "missing_market_prices":
        derivations.append(
            (
                _prices_expected_from(window.now),
                ("prices_expected_from", lambda r: _prices_expected_from(r.window.now)),
            )
        )
    elif item.key == "overdue_production_imports":
        derivations.append(
            (
                window.cutoff - PRODUCTION_IMPORT_WAIT,
                ("import_overdue_before", lambda r: r.window.cutoff - PRODUCTION_IMPORT_WAIT),
            )
        )
    return derivations


def _expected_dynamic_slots() -> set[str]:
    slots = {
        "now",
        "cutoff",
        "recent",
        "stale_before",
        "import_overdue_before",
        "prices_expected_from",
        "invalid_recipient_ids",
        "waiting_step_ids",
        "shadow_missing_ids",
        "outage_unresolved_ids",
        "overdue_forecast_update_ids",
        "tomorrow_reference",
        "unreadable_reference",
        "unreadable_window_end",
    }
    slots.update(f"tomorrow_day:{zone}" for zone in QUALIFIED_ZONES)
    slots.update(f"late_morning_slot:{offset}" for offset in range(LATE_MORNINGS_DAYS))
    slots.update(
        f"unreadable_gate:{member.value}:{outcome.value}"
        for member in Member
        for outcome in _UNREADABLE_OUTCOMES
    )
    return slots


@dataclass(frozen=True, slots=True)
class _CompiledCountsQuery:
    sql: str
    template_params: tuple[Any, ...]
    dynamic_slots: tuple[tuple[int, _ParamResolver], ...]

    def bind(self, inputs: _RuntimeInputs) -> list[Any]:
        bound = list(self.template_params)
        for index, resolver in self.dynamic_slots:
            bound[index] = resolver(inputs)
        return bound


def _compile_scope(
    scope: Scope,
    table: Callable[[], QuerySet[Any]],
    indexed_checks: Sequence[tuple[int, Check]],
    *,
    hour: int = 12,
    minute: int = 34,
) -> tuple[
    sql.Composable, tuple[object, ...], dict[tuple[object, ...], tuple[str, _ParamResolver]]
]:
    derivations: list[tuple[object, tuple[str, _ParamResolver]]] = []
    conditions: dict[Check, Q] = {}
    for index, item in indexed_checks:
        sentinel = _sentinel_window(index, hour=hour, minute=minute)
        derivations.extend(_check_sentinel_derivations(item, sentinel))
        conditions[item] = item.condition(sentinel)
    sentinel_map = _build_sentinel_map(derivations)

    annotations: dict[str, Any] = {
        f"c_{pos}": ExpressionWrapper(condition, output_field=BooleanField())
        for pos, condition in enumerate(conditions.values())
    }
    selected = ["_pk", *(f"c_{pos}" for pos in range(len(conditions)))]
    if scope not in _PLATFORM_SCOPES:
        annotations["_internal"] = ExpressionWrapper(_internal(scope), output_field=BooleanField())
        selected.append("_internal")
    has_per_account = any(item.per_account for item in conditions)
    if has_per_account:
        annotations["_account_id"] = F(f"{ACCOUNT}id")
        selected.append("_account_id")

    inner = table().order_by()
    # Evaluate complex plant subqueries once per row without duplicating them into WHERE.
    if scope != "plants":
        inner = inner.filter(reduce(or_, conditions.values()))
    inner = inner.annotate(_pk=F("pk"), **annotations).values(*selected)
    inner_sql, inner_params = inner.query.sql_with_params()

    entries: list[sql.Composable] = []
    for pos, item in enumerate(conditions):
        flag = sql.Identifier(f"c_{pos}")
        target = (
            sql.SQL("DISTINCT {}").format(sql.Identifier("_account_id"))
            if item.per_account
            else sql.Identifier("_pk")
        )
        if scope in _PLATFORM_SCOPES:
            entries.append(
                sql.SQL("{}, COUNT({}) FILTER (WHERE {} IS TRUE)").format(
                    sql.Literal(item.key), target, flag
                )
            )
        else:
            entries.append(
                sql.SQL("{}, COUNT({}) FILTER (WHERE {} IS TRUE AND _internal IS NOT TRUE)").format(
                    sql.Literal(item.key), target, flag
                )
            )
            entries.append(
                sql.SQL("{}, COUNT({}) FILTER (WHERE {} IS TRUE AND _internal IS TRUE)").format(
                    sql.Literal(f"internal_{item.key}"), target, flag
                )
            )
    scope_sql = sql.SQL("SELECT jsonb_build_object({}) FROM ({}) AS _s").format(
        sql.SQL(", ").join(entries),
        sql.SQL(inner_sql),
    )
    return scope_sql, inner_params, sentinel_map


def _resolve_scope_params(
    scope_params: Sequence[object],
    sentinel_map: Mapping[tuple[object, ...], tuple[str, _ParamResolver]],
    offset: int,
) -> tuple[list[tuple[int, _ParamResolver]], set[str], list[tuple[object, ...]]]:
    dynamic_slots: list[tuple[int, _ParamResolver]] = []
    matched_slots: set[str] = set()
    signature: list[tuple[object, ...]] = []
    for pos, param in enumerate(scope_params):
        key = _param_key(param)
        slot = sentinel_map.get(key)
        if slot is not None:
            slot_name, resolver = slot
            matched_slots.add(slot_name)
            dynamic_slots.append((offset + pos, resolver))
            signature.append(("slot", slot_name))
        else:
            _assert_no_leaked_sentinel(param)
            signature.append(("static", key))
    return dynamic_slots, matched_slots, signature


@cache
def _compiled_counts_query() -> _CompiledCountsQuery:
    indexed_by_scope: dict[Scope, list[tuple[int, Check]]] = defaultdict(list)
    for index, item in enumerate(CHECKS):
        indexed_by_scope[item.scope].append((index, item))

    branches: list[sql.Composable] = []
    template_params: list[object] = []
    dynamic_slots: list[tuple[int, _ParamResolver]] = []
    matched_slots: set[str] = set()

    for scope, table in TABLES.items():
        if scope == "weather":
            continue
        scope_sql, scope_params, sentinel_map = _compile_scope(
            scope, table, indexed_by_scope[scope]
        )
        alt_sql, alt_params, alt_sentinel_map = _compile_scope(
            scope,
            table,
            indexed_by_scope[scope],
            hour=_ALT_SENTINEL_HOUR,
            minute=_ALT_SENTINEL_MINUTE,
        )
        if scope_sql.as_string() != alt_sql.as_string():
            raise RuntimeError(f"Delivery health scope {scope!r} condition branched on window time")
        offset = len(template_params)
        scope_slots, scope_matched, scope_sig = _resolve_scope_params(
            scope_params, sentinel_map, offset
        )
        _, _, alt_sig = _resolve_scope_params(alt_params, alt_sentinel_map, offset)
        if scope_sig != alt_sig:
            raise RuntimeError(f"Delivery health scope {scope!r} condition branched on window time")
        branches.append(scope_sql)
        matched_slots.update(scope_matched)
        dynamic_slots.extend(scope_slots)
        template_params.extend(scope_params)

    _assert_all_expected_slots_matched(_expected_dynamic_slots(), matched_slots)
    statement = sql.SQL(" UNION ALL ").join(branches).as_string()
    return _CompiledCountsQuery(statement, tuple(template_params), tuple(dynamic_slots))


def _counts(window: Window) -> tuple[dict[str, int], dict[str, int]]:
    # One aggregate row per scope, including empty tables. UNION ALL keeps the counts
    # independent of other scopes while reading them in one statement.
    weather_conditions = {
        item.key: item.condition(window) for item in CHECKS if item.scope == "weather"
    }
    counts: dict[str, int] = weather_counts(weather_conditions)
    compiled = _compiled_counts_query()
    unresolved = current_unresolved_references()
    inputs = _runtime_inputs(
        window,
        invalid_recipient_region_ids(),
        waiting.waiting_steps(window.now, unresolved=unresolved).keys(),
        regions_missing_shadow_issue(window.now),
        unresolved.keys(),
        overdue_forecast_update_region_ids(window.now),
    )
    with connection.cursor() as cursor:
        cursor.execute(compiled.sql, compiled.bind(inputs))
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
        restore_hold=standing_hold(),
    )
