import json
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cached_property, partial, reduce
from operator import or_
from typing import Any, Literal

from django.conf import settings
from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Case,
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
    When,
)
from django.db.models import Window as SqlWindow
from django.db.models.functions import Greatest
from django.db.models.lookups import IsNull, LessThan
from django.db.models.sql.compiler import SQLCompiler
from psycopg import sql

from pyracast.accounts.models import OutboundMail, OutboundMailStatus, ServiceCursor
from pyracast.background.broker import QueueState, queue_states
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, HEARTBEAT_LAG, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE
from pyracast.links.accounts import active_grants
from pyracast.links.models import SourceAccount
from pyracast.mail.errors import SENDER_FAILURES
from pyracast.market_rules.dollar_rates import DOLLAR_RATE_UNREAD, UNREAD_FOR
from pyracast.metering import jobs as metering_jobs
from pyracast.metering.collection_models import ANSWERED
from pyracast.metering.directory_models import DirectoryConflict
from pyracast.metering.market_prices import missing_price_condition
from pyracast.metering.market_priority import (
    daily_meter,
    due_requirements,
    meters_of,
    plan_units_of,
    watched_price_feeds,
)
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    MarketAccount,
    MeterRequest,
    MeterRequirement,
    OfficialAttempt,
    OfficialIncident,
)
from pyracast.metering.official_publication_models import FINAL_CONTRACT
from pyracast.metering.official_schedule_status import ScheduleSteps
from pyracast.metering.requirements import open_meter_incidents
from pyracast.metering.status import (
    failed_meter_jobs,
    regions_with_capacity_refused_official_schedules,
    regions_with_changed_market_responses,
    regions_with_silent_meters,
)
from pyracast.method_forecasts.background_admission import (
    NOT_WAITING_FOR_APPROVAL,
    PRODUCTION_IMPORT_WAITING,
    actionable_production_import,
)
from pyracast.method_forecasts.centre_weather import sources_of
from pyracast.method_forecasts.feed_ranks import silent_points
from pyracast.method_forecasts.forecast_update_reconcile import (
    failed_forecast_update_regions,
    overdue_forecast_update_region_ids,
)
from pyracast.method_forecasts.grid_cells import grid_change_queryset, open_grid_change_condition
from pyracast.method_forecasts.kept_past import (
    PAST_DIFFERENCE,
    difference_alarm,
)
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.overdue_first_forecasts import regions_without_their_first_forecast
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    above_power_by_region,
    not_forecast_yet_region_ids,
)
from pyracast.method_forecasts.scheduler import (
    late_morning_counts,
    morning_goes_on,
    regions_missing_tomorrow,
    regions_with_a_silent_model,
    regions_with_broken_version,
    regions_with_failed_version,
    regions_with_stopped_forecasts,
    silent_forecasts_in_turn,
    unreadable_weather,
)
from pyracast.method_forecasts.slots import WAITING as METHOD_WAITING
from pyracast.method_forecasts.slots import due_slot_jobs, failed_mornings, issuable
from pyracast.method_forecasts.stop_judgement_runtime import regions_with_stops_unjudged
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import (
    attention_conditions,
    weather_count_split,
)
from pyracast.notifications import outbox
from pyracast.notifications.delivery_ends import MAY_HAVE_ARRIVED, OPEN_STATUSES, outages_unchecked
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
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus, RestoreHold
from pyracast.orchestration.restore_hold import standing_hold
from pyracast.orchestration.standing_faults import LASTING, standing_since
from pyracast.orchestration.statement_share import heavy_sample
from pyracast.outreach.models import MailRefusal, SenderDetails
from pyracast.outreach.refusals import entered_too_late
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants.models import (
    ProductionImportJobStatus,
    ProductionImportStopReason,
    active_plant,
)
from pyracast.plants.morning_work import morning_phase
from pyracast.plants.present_version import PRESENT_VERSION, at_the_morning
from pyracast.regions.customer_order import (
    customer_regions,
    region_ids,
    silent_by,
    unseen_by_customers,
)
from pyracast.regions.models import Region, RegionStatus, active_region
from pyracast.update_clock import (
    QUIET_AFTER,
    QUIET_BEFORE,
    in_update_window,
    morning_of,
)
from pyracast.weather_centres.country_runs import OLDER_WEATHER_UNREAD, unread_for_days
from pyracast.weather_centres.reads import (
    newest_arrived_runs,
    silent_condition,
    silent_sources_sql,
    watched_sources,
)
from pyracast.weather_centres.runs import Source

logger = logging.getLogger(__name__)

# The console uses the dispatcher's heartbeat lag; the command takes it as its default.
DISPATCH_LAG = HEARTBEAT_LAG
RECENT_WINDOW = timedelta(days=7)
PRODUCTION_IMPORT_WAIT = QUIET_BEFORE + QUIET_AFTER + LEASE

type Scope = Literal[
    "forecast_past",
    "grid",
    "weather",
    "weather_centres",
    "older_weather",
    "plants",
    "sites",
    "deliveries",
    "mail",
    "outreach",
    "outreach_refusals",
    "metering",
    "production_imports",
    "market_incidents",
    "market_acquisitions",
    "market_account",
    "market_prices",
    "dollar_rates",
    "official_schedules",
]


@dataclass(frozen=True)
class Window:
    now: datetime
    lag: timedelta
    plan_steps: Mapping[int, ScheduleSteps] | None = None
    # A caller that lists the waiting steps itself passes them in.
    steps: Mapping[int, tuple[waiting.WaitingStep, ...]] | None = None

    @property
    def cutoff(self) -> datetime:
        return self.now - self.lag

    @property
    def recent(self) -> datetime:
        return self.now - RECENT_WINDOW

    @cached_property
    def waiting(self) -> Mapping[int, tuple[waiting.WaitingStep, ...]]:
        if self.steps is not None:
            return self.steps
        return waiting.waiting_steps(self.now, plan_steps=self.plan_steps)

    @cached_property
    def restore_hold(self) -> RestoreHold | None:
        return standing_hold()

    # Several checks ask the next two questions. Read once and bound as ids, the joins behind them
    # are not planned again for each check.
    @cached_property
    def customers(self) -> QuerySet[Region]:
        return Region.objects.filter(_regions(customer_regions().values_list("pk", flat=True)))

    @cached_property
    def plants_in_turn(self) -> Mapping[int, int]:
        """The plant of each of the `silent_forecasts_in_turn`."""
        jobs = silent_forecasts_in_turn(self.now, self.customers)
        return dict(jobs.values_list("pk", "plant_id"))

    @cached_property
    def above_power(self) -> Mapping[int, ForecastReason]:
        return above_power_by_region(self.now)

    @cached_property
    def without_first_forecast(self) -> Collection[int]:
        return regions_without_their_first_forecast(self.now)


class Told(StrEnum):
    """What the operator's mail tells of a fault; every fault stands in the console."""

    NOTHING = "nothing"
    BEGINNING = "beginning"
    BOTH_ENDS = "both_ends"


@dataclass(frozen=True)
class Check:
    key: str
    scope: Scope
    condition: Callable[[Window], Q]
    alarm: bool = True
    # A mail only where the operator must act now or a customer may miss an email or a forecast.
    told: Told = Told.NOTHING
    # Each row is a past event, told once, not a state that lasts until it is repaired.
    event: bool = False
    # A plant's own trouble can last for weeks. At a plant that nobody outside Pyracast sees it is
    # counted apart, or its standing alarm would hide the same trouble at a customer's.
    customers_only: bool = False


TABLES: Mapping[Scope, Callable[[], QuerySet[Any]]] = {
    "forecast_past": ServiceCursor.objects.all,
    "grid": grid_change_queryset,
    "weather": current_point_feeds,
    # The forecast can do without any one of them, so nothing else says that one fell silent.
    "weather_centres": lambda: newest_arrived_runs(watched_sources(sources_of(PRESENT_VERSION))),
    "older_weather": ServiceCursor.objects.all,
    "plants": lambda: Region.objects.active().filter(status=RegionStatus.APPROVED),
    # Steps also wait at plants not approved yet; the other plant checks read approved ones.
    "sites": Region.objects.active,
    "market_incidents": open_meter_incidents,
    "market_acquisitions": lambda: MeterRequirement.objects.filter(
        period__collection__status="active"
    ),
    "market_account": MarketAccount.objects.all,
    "market_prices": watched_price_feeds,
    "dollar_rates": ServiceCursor.objects.all,
    "deliveries": lambda: NotificationDelivery.objects.defer("prepared_message").filter(
        active_region("schedule__region__")
    ),
    "mail": scoped_mail,
    "outreach": SenderDetails.objects.all,
    "outreach_refusals": MailRefusal.objects.all,
    "official_schedules": lambda: OfficialIncident.objects.select_related(
        "resource", "resource__stopped_by"
    ),
    "metering": lambda: EpiasCollectionJob.objects.filter(active_plant("plant__")),
    "production_imports": lambda: import_jobs.summaries().filter(active_plant("plant__")),
}


SILENT: Mapping[Scope, Callable[[QuerySet[Region]], Q]] = {
    "plants": partial(silent_by, "pk", region_ids),
    "sites": partial(silent_by, "pk", region_ids),
    "metering": partial(silent_by, "plant__region", region_ids),
    "market_incidents": partial(silent_by, "collection", meters_of),
    "official_schedules": partial(silent_by, "resource", plan_units_of),
    "weather": silent_points,
}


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


def _steps_waiting(window: Window) -> Q:
    return _regions(window.waiting.keys())


def _not_forecast_yet(window: Window) -> Q:
    return Q(pk__in=not_forecast_yet_region_ids(window.now))


RESTORED = Q(last_error=NotificationDeliveryError.RESTORED)


def _recent(window: Window, **lookups: object) -> Q:
    return Q(scheduled_for__gte=window.recent, **lookups)


def _overdue_notifications(window: Window) -> Q:
    # A retry and a wait for the forecast move `available_at`, so a regular email and any tried
    # or retrying one are late by the time they were promised for.
    late = Q(scheduled_for__lt=window.cutoff) & (
        Q(gate="") | Q(attempts__gt=0) | Q(status=NotificationDeliveryStatus.RETRY)
    )
    untried = Q(status__in=REMINDER_WAITING, available_at__lt=window.cutoff)
    return Q(status__in=OPEN_STATUSES) & ~Q(update_decision_reason__in=PARKED) & (late | untried)


def _sender_refused(window: Window) -> Q:
    """One mail account sends every email, so whichever left since proves that it works again. A
    refusal leaves its own time, or that of the next attempt, in `available_at`."""
    forecasts = NotificationDelivery.objects.filter(sent_at__gt=OuterRef("available_at"))
    others = OutboundMail.objects.filter(
        status=OutboundMailStatus.SENT, finished_at__gt=OuterRef("available_at")
    )
    return (
        # Sent emails are kept no longer than this; an older refusal has lost its proof.
        Q(last_error__in=SENDER_FAILURES, available_at__gt=window.now - outbox.FINISHED_MAIL_KEPT)
        & ~Q(Exists(forecasts))
        & ~Q(Exists(others))
    )


def _method_job_regions(jobs: QuerySet[MethodSlotJob]) -> Q:
    return Q(pk__in=jobs.values("plant__region_id"))


def _overdue_method_jobs(window: Window) -> Q:
    due = due_slot_jobs(window.now).filter(
        status__in=METHOD_WAITING, available_at__lt=window.cutoff
    )
    # A failed attempt moves `available_at`, so a tried morning is late by its own time,
    # including while a subsequent retry is running, until a check succeeds and clears
    # `last_error`.
    tried = MethodSlotJob.objects.filter(
        morning_phase(),
        at_the_morning("slot_at"),
        issuable(),
        ~Q(last_error=""),
        Q(status__in=METHOD_WAITING, attempts__gt=0) | Q(status=SlotStatus.RUNNING, attempts__gt=1),
        slot_at=morning_of(window.now - QUIET_AFTER),
    )
    return _method_job_regions((due | tried).exclude(pk__in=window.plants_in_turn))


def _interrupted_method_jobs(window: Window) -> Q:
    return _method_job_regions(
        due_slot_jobs(window.now).filter(claimable(SlotStatus.RUNNING, window.now))
    )


def _failed_method_jobs(_window: Window) -> Q:
    return _method_job_regions(failed_mornings())


def _market_refused(window: Window) -> Q:
    # An answered call empties `last_call_status`; the end of the pause alone proves nothing, but
    # without a call for a while the account may simply have no work.
    paused = Q(provider_pause_until__gt=window.now)
    untried = Q(provider_pause_until__gt=window.now - 2 * window.lag) & ~Q(last_call_status="")
    return paused | untried


def _overdue_market_acquisitions(window: Window) -> Q:
    # The market account takes one request at a time, so a night's reads queue for hours by design.
    return Q(background=False, status="pending", available_at__lt=window.cutoff) & (
        Q(retry_until__isnull=True)
        | _no_market_request_since(window.cutoff)
        | Q(pk__in=_night_reads_past_their_end(window))
    )


def _no_market_request_since(moment: datetime) -> Q:
    # Meter reads and official plans; nothing else takes the account ahead of a night's reads.
    # Neither log has an index on its time, so only the newest row of each is read.
    read = MeterRequest.objects.order_by("-pk").values("requested_at")[:1]
    plan = OfficialAttempt.objects.order_by("-pk").values("started_at")[:1]
    newest = Greatest(Subquery(read), Subquery(plan))
    return Q(LessThan(newest, moment)) | Q(IsNull(newest, True))


def _night_reads_past_their_end(window: Window) -> QuerySet[MeterRequirement, int]:
    # Reads of plants nobody looks at yet may wait for the next night, but their reads of yesterday
    # go before everybody's older days (market_priority.py).
    now = window.now
    silent = unseen_by_customers("period__collection", meters_of, window.customers)
    turn = SqlWindow(
        Count("pk"),
        order_by=(
            Case(When(daily_meter(), then=0), default=1),
            Case(When(silent, then=1), default=0),
            "retry_until",
        ),
    )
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
        .filter(~silent | daily_meter() & Q(available_at__lte=now))
        .annotate(
            served_by=Case(
                When(silent, then=None),
                default=ExpressionWrapper(now + wait, output_field=DateTimeField()),
            )
        )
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
    # Only yesterday's answers are stored beside the night's reads and the morning's forecasts;
    # older days wait for the end of both.
    yesterday = window.now.astimezone(TIMEZONE).date() - timedelta(days=1)
    overdue = Q(target_date__gte=yesterday)
    if not in_update_window(window.now):
        overdue |= ~morning_goes_on(window.now) & (
            _no_market_request_since(window.cutoff) | ~_night_reads_go_on(window)
        )
    return _waiting_answers() & Q(available_at__lt=window.cutoff) & overdue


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
    Check(
        "meter_identity_contradictions",
        "plants",
        _meter_identity_contradictions,
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "invalid_reminder_recipients",
        "plants",
        lambda _: _regions(invalid_recipient_region_ids()),
        told=Told.BOTH_ENDS,
    ),
    Check(
        "tomorrow_missing",
        "plants",
        lambda window: Q(
            pk__in=regions_missing_tomorrow(
                window.now, plants_in_turn=set(window.plants_in_turn.values())
            )
        ),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "forecasts_stopped",
        "plants",
        lambda window: Q(pk__in=regions_with_stopped_forecasts(window.now)),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "first_forecast_missing",
        "plants",
        lambda window: _regions(window.without_first_forecast),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        PAST_DIFFERENCE,
        "forecast_past",
        lambda window: difference_alarm(window.now),
    ),
    Check(
        "forecast_version_failed",
        "plants",
        lambda window: Q(pk__in=regions_with_failed_version(window.now)),
        customers_only=True,
    ),
    Check(
        "forecast_version_broken",
        "plants",
        lambda window: _regions(regions_with_broken_version(window.now)),
        # It clears once the version works anywhere, which does not repair the plants it failed at.
        told=Told.BEGINNING,
    ),
    Check("regular_mail_not_planned", "plants", _regular_mail_not_planned, told=Told.BOTH_ENDS),
    Check(
        "full_stops_not_checked",
        "plants",
        lambda window: Q(pk__in=regions_with_stops_unjudged(window.now)),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "meter_days_missing",
        "plants",
        lambda window: Q(pk__in=regions_with_silent_meters(window.now)),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check("overdue_method_jobs", "plants", _overdue_method_jobs, told=Told.BOTH_ENDS),
    Check("interrupted_method_jobs", "plants", _interrupted_method_jobs),
    Check(
        "failed_method_jobs",
        "plants",
        _failed_method_jobs,
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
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
        "weather_model_silent",
        "plants",
        lambda window: Q(pk__in=regions_with_a_silent_model(window.now)),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "weather_without_access",
        "weather",
        lambda window: attention_conditions(window.now)["weather_without_access"],
        told=Told.BOTH_ENDS,
    ),
    Check(
        "weather_history_stopped",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_stopped"],
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "weather_history_no_data",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_no_data"],
        customers_only=True,
    ),
    Check(
        "weather_history_load_limit",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_load_limit"],
        alarm=False,
    ),
    Check(
        "weather_centre_silent",
        "weather_centres",
        lambda window: silent_condition(window.now, watched_sources(sources_of(PRESENT_VERSION))),
        told=Told.BOTH_ENDS,
    ),
    Check(
        OLDER_WEATHER_UNREAD,
        "older_weather",
        lambda window: unread_for_days(window.now),
        told=Told.BOTH_ENDS,
    ),
    Check(
        "plants_not_forecast_yet",
        "plants",
        _not_forecast_yet,
        alarm=False,
    ),
    Check(
        "production_above_power",
        "plants",
        lambda window: _regions(window.above_power),
        alarm=False,
    ),
    Check(
        "weather_grid_cell_changed",
        "grid",
        lambda _: open_grid_change_condition(),
        alarm=False,
    ),
    Check(
        "market_response_changed",
        "plants",
        lambda window: Q(pk__in=regions_with_changed_market_responses()),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "open_market_incidents",
        "market_incidents",
        lambda _: Q(collection__status__in=("active", "blocked_directory")),
        customers_only=True,
    ),
    Check(
        "paused_market_incidents",
        "market_incidents",
        lambda _: Q(collection__status="stopped"),
        alarm=False,
    ),
    Check("market_refused", "market_account", _market_refused, told=Told.BOTH_ENDS),
    Check(
        "overdue_market_acquisitions",
        "market_acquisitions",
        _overdue_market_acquisitions,
        told=Told.BOTH_ENDS,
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
        DOLLAR_RATE_UNREAD,
        "dollar_rates",
        lambda w: Q(scope=DOLLAR_RATE_UNREAD, updated_at__lte=w.now - UNREAD_FOR),
    ),
    Check(
        "official_schedule_incidents",
        "official_schedules",
        lambda _: (
            Q(status="open")
            & (Q(resource__isnull=True) | Q(resource__state="active"))
            & ~Q(resource__contract_version=FINAL_CONTRACT)
        ),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "final_plan_incidents",
        "official_schedules",
        lambda _: Q(
            status="open", resource__state="active", resource__contract_version=FINAL_CONTRACT
        ),
        customers_only=True,
        told=Told.BOTH_ENDS,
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
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(waiting.CHECK_KEY, "sites", _steps_waiting, customers_only=True, told=Told.BEGINNING),
    Check(
        "overdue_notifications",
        "deliveries",
        _overdue_notifications,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "failed_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            status__in=(NotificationDeliveryStatus.FAILED, NotificationDeliveryStatus.UNCERTAIN),
        ),
        told=Told.BEGINNING,
        event=True,
    ),
    Check(
        "missed_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            status=NotificationDeliveryStatus.SKIPPED,
            last_error__in=(
                NotificationDeliveryError.MISSED_SCHEDULE,
                NotificationDeliveryError.DELIVERY_DEADLINE_EXCEEDED,
            ),
        ),
        told=Told.BEGINNING,
        event=True,
    ),
    Check(
        "unavailable_forecasts",
        "deliveries",
        lambda window: (
            _recent(window, forecast_kind=PreparedMessageKind.UNAVAILABLE)
            & MAY_HAVE_ARRIVED
            & ~RESTORED
        ),
        told=Told.BEGINNING,
        event=True,
    ),
    Check(
        "partial_forecasts",
        "deliveries",
        lambda window: _recent(window, forecast_complete=False) & MAY_HAVE_ARRIVED & ~RESTORED,
        told=Told.BEGINNING,
        event=True,
    ),
    Check(
        "unchecked_outage_notifications",
        "deliveries",
        lambda window: outages_unchecked(window.now),
        told=Told.BOTH_ENDS,
    ),
    Check(
        "mail_authentication_failures",
        "deliveries",
        _sender_refused,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "saved_forecast_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            forecast_kind=PreparedMessageKind.SAVED_COMPLETE,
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
            # A failed attempt moves `available_at`.
            | Q(
                status__in=(OutboundMailStatus.RETRY, OutboundMailStatus.SENDING),
                attempts__gt=0,
                created_at__lt=window.cutoff,
            )
        ),
        told=Told.BOTH_ENDS,
    ),
    Check(
        "failed_outbound_mail",
        "mail",
        lambda window: Q(status=OutboundMailStatus.FAILED, finished_at__gte=window.recent),
    ),
    Check(
        "uncertain_outbound_mail",
        "mail",
        lambda window: Q(status=OutboundMailStatus.UNCERTAIN, finished_at__gte=window.recent),
    ),
    Check(
        "outreach_mailbox_refused",
        "outreach",
        lambda _window: Q(mailbox_refused_at__isnull=False),
        told=Told.BOTH_ENDS,
    ),
    Check(
        "register_refusal_late",
        "outreach_refusals",
        lambda window: entered_too_late(window.now),
        told=Told.BOTH_ENDS,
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
        lambda _: Q(pk__in=failed_meter_jobs().values("pk")),
        customers_only=True,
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
            & (
                NOT_WAITING_FOR_APPROVAL
                | Q(plant__region__approved_at__lt=window.cutoff - PRODUCTION_IMPORT_WAIT)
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
        "overdue_forecast_updates",
        "plants",
        lambda window: _regions(overdue_forecast_update_region_ids(window.now)),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
    Check(
        "failed_forecast_updates",
        "plants",
        lambda _: Q(pk__in=failed_forecast_update_regions()),
        customers_only=True,
        told=Told.BOTH_ENDS,
    ),
)
_BY_KEY = {item.key: item for item in CHECKS}


def check(key: str) -> Check:
    return _BY_KEY[key]


def listed(item: Check, window: Window) -> QuerySet[Any]:
    return TABLES[item.scope]().filter(item.condition(window), ~_internal(item.scope))


def listed_customers_first(item: Check, window: Window, *newest: str) -> QuerySet[Any]:
    rows = listed(item, window)
    if not item.customers_only:
        return rows.order_by(*newest)
    return rows.order_by(
        Case(When(SILENT[item.scope](window.customers), then=1), default=0), *newest
    )


def _internal(scope: Scope) -> Q:
    fields = {
        "plants": "tenant__is_internal",
        "sites": "tenant__is_internal",
        "deliveries": "schedule__region__tenant__is_internal",
        "metering": "plant__region__tenant__is_internal",
        "production_imports": "plant__region__tenant__is_internal",
        "mail": "internal_mail",
    }
    return Q(**{fields[scope]: True}) if scope in fields else Q(pk__in=[])


_PLATFORM_SCOPES: frozenset[Scope] = frozenset(
    (
        "forecast_past",
        "outreach",
        "outreach_refusals",
        "weather",
        "weather_centres",
        "older_weather",
        "grid",
        "official_schedules",
        "market_incidents",
        "market_acquisitions",
        "market_account",
        "market_prices",
        "dollar_rates",
    )
)


def _scope_counts(
    scope: Scope, checks: Sequence[Check], window: Window
) -> tuple[sql.Composable, tuple[Any, ...]]:
    if scope == "weather_centres":
        watched = watched_sources(sources_of(PRESENT_VERSION))
        sources_sql, source_params = silent_sources_sql(window.now, watched)
        return (
            sql.SQL(
                "SELECT jsonb_build_object('silent_weather_sources', "
                "COALESCE(jsonb_agg(source ORDER BY source), '[]'::jsonb)) FROM ({}) AS sources"
            ).format(sources_sql),
            tuple(source_params),
        )
    conditions = [item.condition(window) for item in checks]
    annotations: dict[str, Any] = {
        f"c_{pos}": ExpressionWrapper(condition, output_field=BooleanField())
        for pos, condition in enumerate(conditions)
    }
    if any(item.customers_only for item in checks):
        annotations["_silent"] = ExpressionWrapper(
            SILENT[scope](window.customers), output_field=BooleanField()
        )
    if scope not in _PLATFORM_SCOPES:
        annotations["_internal"] = ExpressionWrapper(_internal(scope), output_field=BooleanField())

    inner = TABLES[scope]().order_by()
    # Evaluate complex plant subqueries once per row without duplicating them into WHERE.
    if scope != "plants":
        inner = inner.filter(reduce(or_, conditions))
    inner = inner.annotate(_pk=F("pk"), **annotations).values("_pk", *annotations)
    inner_sql, params = inner.query.sql_with_params()

    entries: list[sql.Composable] = []
    for pos, item in enumerate(checks):
        flag = sql.Identifier(f"c_{pos}")
        ordinary = "" if scope in _PLATFORM_SCOPES else " AND _internal IS NOT TRUE"
        groups = [(item.key, ordinary)]
        if item.customers_only:
            groups = [
                (item.key, f"{ordinary} AND _silent IS NOT TRUE"),
                (f"silent_{item.key}", f"{ordinary} AND _silent IS TRUE"),
            ]
        if ordinary:
            groups.append((f"internal_{item.key}", " AND _internal IS TRUE"))
        entries.extend(
            sql.SQL("COUNT(_pk) FILTER (WHERE {} IS TRUE{}) AS {}").format(
                flag, sql.SQL(group), sql.Identifier(name)
            )
            for name, group in groups
        )
    # A row, since a function such as jsonb_build_object takes 100 arguments at most.
    statement = sql.SQL("SELECT to_jsonb(_c) FROM (SELECT {} FROM ({}) AS _s) AS _c").format(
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


def _weather_conditions(window: Window) -> dict[str, Q]:
    silent = SILENT["weather"](window.customers)
    conditions = {}
    for item in CHECKS:
        if item.scope != "weather":
            continue
        condition = item.condition(window)
        conditions[item.key] = condition & ~silent if item.customers_only else condition
        if item.customers_only:
            conditions[f"silent_{item.key}"] = condition & silent
    return conditions


def _counts_with_details(
    window: Window,
) -> tuple[
    dict[str, int], dict[str, int], dict[str, int], int, datetime | None, tuple[Source, ...]
]:
    weather_split = weather_count_split(_weather_conditions(window), window.now)
    raw: dict[str, Any] = dict(weather_split.counts)
    # One aggregate row per scope, including empty tables. UNION ALL keeps the counts
    # independent of other scopes while reading them in one statement.
    statement, params = _counts_query(window)
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        for (row,) in cursor.fetchall():
            raw.update(json.loads(row))
    silent_sources_found = tuple(Source(source_id) for source_id in raw["silent_weather_sources"])
    raw["weather_centre_silent"] = len(silent_sources_found)
    return (
        {item.key: int(raw[item.key]) for item in CHECKS},
        {
            item.key: int(raw[f"internal_{item.key}"])
            for item in CHECKS
            if item.scope not in _PLATFORM_SCOPES
        },
        {item.key: int(raw[f"silent_{item.key}"]) for item in CHECKS if item.customers_only},
        weather_split.closed_refusal_alert,
        weather_split.open_stopped_since,
        silent_sources_found,
    )


def _counts(window: Window) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    counts, internal, silent, _, _, _ = _counts_with_details(window)
    return counts, internal, silent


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
    rows = {
        row.phase: row
        for row in DispatcherStatus.objects.annotate(
            directory_blocked=Exists(DirectoryConflict.objects.filter(passes=2))
        )
    }
    states = []
    for phase in DispatcherPhase:
        row = rows.get(phase)
        if row is None:
            states.append(PhaseState(phase, None, None, "", None, None, healthy=False))
            continue
        error = row.last_error
        if phase == DispatcherPhase.METERING and row.directory_blocked and not error:
            error = "market_directory_region_busy"
        healthy = row.succeeded_at is not None and row.succeeded_at >= window.cutoff and not error
        states.append(
            PhaseState(
                phase,
                row.attempted_at,
                row.succeeded_at,
                error,
                row.duration_ms,
                row.published,
                healthy,
            )
        )
    return tuple(states)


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


def link_issues(now: datetime) -> tuple[int, ...]:
    if not settings.PYRACAST_PLANT_LINKS:
        return ()
    grants = (
        active_grants()
        .filter(account__due_at__isnull=False)
        .values_list(
            "account_id",
            "account__status",
            "account__last_success",
            "account__pace",
            "granted_at",
            "refusal",
            "account__refusal",
        )
    )
    setups = SourceAccount.objects.filter(
        workspace__isnull=False, phase="checking", status="blocked"
    ).values_list("pk", flat=True)
    return tuple(
        sorted(
            set(setups)
            | {
                pk
                for pk, status, last, pace, granted, refusal, reason in grants
                if (
                    status == "blocked"
                    or (last or granted) < now - timedelta(days=1)
                    or refusal not in {"", "pending"}
                    or reason == "candidate_refused"
                    or any(state.get("waiting") for state in pace.values())
                )
            }
        )
    )


@dataclass(frozen=True)
class HealthReport:
    checked_at: datetime
    phases: tuple[PhaseState, ...]
    counts: Mapping[str, int]
    broker: BrokerState | None = None
    # While a restore hold stands, no scheduled work runs and only requested mail goes out.
    restore_hold: RestoreHold | None = None
    internal_counts: Mapping[str, int] = field(default_factory=dict)
    # Plants that nobody outside Pyracast sees; `counts` leaves them out.
    silent_counts: Mapping[str, int] = field(default_factory=dict)
    # The part of the last hour's database time that one statement took, when it was too much.
    heavy_statement: float | None = None
    link_issues: tuple[int, ...] = ()
    # When that database timing sample was recorded, shown in Operations diagnostics.
    heavy_statement_taken_at: datetime | None = None
    # When each fault that still stands was first seen.
    since: Mapping[str, datetime] = field(default_factory=dict)
    # Console-only split from the same weather aggregate: recently closed refusals stay in
    # `counts["weather_history_stopped"]` for the public report, excluded from live warnings.
    closed_weather_refusals: int = 0
    # Earliest known onset from an open weather incident or stopped point feed, never from closed
    # refusals recorded in HealthFault.
    weather_stopped_since: datetime | None = None
    # Watched sources currently silent by durable arrival evidence, read in the same aggregate.
    silent_weather_sources: tuple[Source, ...] = ()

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
    def dead_letters(self) -> int:
        """Messages that failed for good; the broker drops them after a week."""
        return 0 if self.broker is None else sum(s.dead_letters or 0 for s in self.broker.queues)

    @property
    def healthy(self) -> bool:
        return (
            not self.unhealthy_phases
            and not self.broker_unreachable
            and not self.missing_queues
            and not self.unconsumed_queues
            and not self.lasting_dead_letters
            and not self.alarms
        )

    @property
    def lasting_dead_letters(self) -> bool:
        """Messages that failed for good, seen for as long as any fault needs to be one."""
        since = self.since.get("dead_letters")
        return bool(self.dead_letters) and since is not None and since <= self.checked_at - LASTING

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
            "silent": dict(self.silent_counts),
            **self.counts,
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
    window: Window | None = None,
) -> HealthReport:
    """A caller that goes on reading about the listed plants passes its `window`."""
    window = window or Window(now, lag)
    counts, internal, silent, closed_weather_refusals, weather_stopped_since, silent_weather = (
        _counts_with_details(window)
    )
    heavy_statement, heavy_taken_at = heavy_sample()
    return HealthReport(
        checked_at=now,
        phases=_phases(window),
        counts=counts,
        internal_counts=internal,
        silent_counts=silent,
        broker=broker,
        restore_hold=window.restore_hold,
        heavy_statement=heavy_statement,
        link_issues=link_issues(now),
        heavy_statement_taken_at=heavy_taken_at,
        since=standing_since(),
        closed_weather_refusals=closed_weather_refusals,
        weather_stopped_since=weather_stopped_since,
        silent_weather_sources=silent_weather,
    )
