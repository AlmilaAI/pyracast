from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from django.db.models import Q, Value
from dramatiq import Actor, Broker

from pyracast.background.actor import job_actor
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.links.runtime import ACTOR as LINKS_ACTOR
from pyracast.links.runtime import collect
from pyracast.market_rules.dollar_rates import deliver_dollar_rates
from pyracast.metering.acquisition import deliver_meter_period
from pyracast.metering.market_directory import deliver_market_directory
from pyracast.metering.market_prices import deliver_market_price
from pyracast.metering.market_priority import DIRECTORY, PRICE, ExtraLiveDue
from pyracast.metering.official_publication_runtime import deliver_official_publication
from pyracast.metering.official_schedule_discovery import (
    DISCOVERY_ACTOR,
    deliver_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import ACTOR, deliver_official_schedule
from pyracast.metering.runtime import deliver_epias
from pyracast.method_forecasts.access_probe import deliver_access_probe
from pyracast.method_forecasts.background_admission import (
    admit_background_projection,
    admit_production_import,
    country_run_pause,
    mark_background_served,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.morning_schedule import (
    morning_opportunity_open,
    open_morning_opportunities,
)
from pyracast.method_forecasts.morning_turns import deliver_in_turn
from pyracast.method_forecasts.past_days_pass import deliver_past_days
from pyracast.method_forecasts.past_delivery import deliver_past
from pyracast.method_forecasts.projection_priority import projection_priorities
from pyracast.method_forecasts.retrospective_throttle import foreground_projection_ready
from pyracast.method_forecasts.slots import open_method_slots
from pyracast.method_forecasts.stop_judgement_runtime import deliver_stop_judgement
from pyracast.method_forecasts.weather_history_delivery import deliver_weather_feed
from pyracast.method_forecasts.weather_requests import centre_run_meter
from pyracast.notifications.issue_mail_status import forget_forecasts
from pyracast.notifications.runtime import deliver_notification, deliver_outbound_mail
from pyracast.outreach.runtime import deliver_outreach_mail
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    Plant,
    active_plant,
    eligible_update_plant,
)
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.weather_centres.collection import deliver_centre_run
from pyracast.weather_centres.country_runs import deliver_country_run


@dataclass(frozen=True)
class JobKind:
    # The actor name is also the job's key in background.deadlines.ACTORS.
    actor: str
    queue: str
    deliver: Callable[[int], None]
    priority: int = 50

    def make_actor(self, broker: Broker) -> Actor[[int], None]:
        return job_actor(broker, self.actor, self.queue, self.deliver, self.priority)


MAIL_QUEUE = "notifications"
BACKGROUND_QUEUE = "retrospective"
REMINDER = JobKind("send_forecast_reminder", MAIL_QUEUE, deliver_notification, priority=20)
OUTBOUND_MAIL = JobKind("send_outbound_mail", MAIL_QUEUE, deliver_outbound_mail, priority=50)


def _worker_turn_waiting(now: datetime) -> bool:
    """Whether a forecast, morning weather look, outage check or forward update needs this run."""
    forward = ForecastUpdateState.objects.filter(
        eligible_update_plant("plant__"),
        (
            Q(
                status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
                available_at__lte=now,
            )
            | claimable(ForecastUpdateStatus.RUNNING, now)
        ),
        lane=ForecastUpdateLane.FORWARD,
    )
    stops = Plant.objects.filter(
        active_plant(),
        current_configuration__isnull=False,
    ).filter(
        Q(stop_judgement_due_at__lte=now)
        | Q(stop_judgement_dispatched_at__gt=now - DISPATCH_RESERVATION)
    )
    return (
        open_method_slots(now, now)
        .order_by()
        .values(hit=Value(1))[:1]
        .union(
            open_morning_opportunities(now, now).order_by().values(hit=Value(1))[:1],
            forward.order_by().values(hit=Value(1))[:1],
            stops.order_by().values(hit=Value(1))[:1],
            all=True,
        )
        .exists()
    )


def _market_kinds(
    extra_live_due: ExtraLiveDue = morning_opportunity_open,
) -> tuple[JobKind, ...]:
    def market_kind(actor: str, deliver_job: Callable[[int], None]) -> JobKind:
        return JobKind(actor, "epias", deliver_job, priority=10)

    return (
        market_kind(
            "collect_epias",
            partial(
                deliver_epias,
                admit_background=partial(
                    admit_background_projection, extra_live_due=extra_live_due
                ),
                classify=projection_priorities,
            ),
        ),
        market_kind(
            "acquire_meter_period",
            partial(
                deliver_meter_period,
                extra_live_due=extra_live_due,
                yield_turn=_worker_turn_waiting,
                yield_history=foreground_projection_ready,
            ),
        ),
        market_kind(DIRECTORY, partial(deliver_market_directory, extra_live_due=extra_live_due)),
        market_kind(ACTOR, partial(deliver_official_schedule, extra_live_due=extra_live_due)),
        market_kind(
            "collect_official_publication",
            partial(deliver_official_publication, extra_live_due=extra_live_due),
        ),
        market_kind(
            DISCOVERY_ACTOR,
            partial(deliver_official_schedule_discovery, extra_live_due=extra_live_due),
        ),
        market_kind(PRICE, partial(deliver_market_price, extra_live_due=extra_live_due)),
    )


MARKET_KINDS = _market_kinds()
(
    METERING,
    METER_ACQUISITION,
    MARKET_DIRECTORY,
    OFFICIAL_SCHEDULE,
    OFFICIAL_PUBLICATION,
    OFFICIAL_SCHEDULE_DISCOVERY,
    MARKET_PRICE,
) = MARKET_KINDS
MORNING_WEATHER = JobKind("collect_morning_weather", "method", deliver_in_turn, priority=10)
WEATHER_ACCESS = JobKind("check_weather_access", "method", deliver_access_probe, priority=10)
METHOD_ISSUE = JobKind("issue_method_forecast", "method", deliver_in_turn, priority=10)
FORECAST_UPDATE_FORWARD = JobKind(
    "update_forecast_forward",
    "method",
    partial(deliver_forecast_update, lane=ForecastUpdateLane.FORWARD),
    priority=20,
)
FORECAST_UPDATE = JobKind(
    "update_forecast_background",
    BACKGROUND_QUEUE,
    partial(deliver_forecast_update, lane=ForecastUpdateLane.BACKGROUND),
    priority=75,
)
KEPT_PAST = JobKind("prepare_forecast_past", BACKGROUND_QUEUE, deliver_past, priority=90)
RETROSPECTIVE_UNIT = JobKind(
    "compute_retrospective_unit",
    BACKGROUND_QUEUE,
    partial(deliver_past_days, forget_mails=forget_forecasts),
    priority=80,
)
PRODUCTION_IMPORT = JobKind(
    "import_production_history",
    BACKGROUND_QUEUE,
    partial(
        deliver_production_import,
        admit_background=admit_production_import,
        mark_served=mark_background_served,
    ),
    priority=80,
)
WEATHER_FEED = JobKind("deliver_weather_feed", BACKGROUND_QUEUE, deliver_weather_feed, priority=80)
CENTRE_RUN = JobKind(
    "collect_centre_run",
    BACKGROUND_QUEUE,
    partial(deliver_centre_run, paid_meter=centre_run_meter),
    priority=80,
)
COUNTRY_RUN = JobKind(
    "collect_country_run",
    BACKGROUND_QUEUE,
    partial(deliver_country_run, pause=country_run_pause),
    priority=95,
)
DOLLAR_RATES = JobKind("read_dollar_rates", BACKGROUND_QUEUE, deliver_dollar_rates, priority=90)
STOP_JUDGEMENT = JobKind("judge_stops", "outages", deliver_stop_judgement, priority=55)
OUTREACH_MAIL = JobKind("send_outreach_mail", "outreach", deliver_outreach_mail, priority=90)
LINKS = JobKind(LINKS_ACTOR, "links", collect)
KINDS = (
    REMINDER,
    OUTBOUND_MAIL,
    *MARKET_KINDS,
    MORNING_WEATHER,
    WEATHER_ACCESS,
    METHOD_ISSUE,
    FORECAST_UPDATE_FORWARD,
    FORECAST_UPDATE,
    RETROSPECTIVE_UNIT,
    KEPT_PAST,
    WEATHER_FEED,
    PRODUCTION_IMPORT,
    STOP_JUDGEMENT,
    CENTRE_RUN,
    COUNTRY_RUN,
    DOLLAR_RATES,
    OUTREACH_MAIL,
    LINKS,
)
QUEUES = tuple(dict.fromkeys(kind.queue for kind in KINDS))
# The mail queue has a worker service of its own (deploy/compose.yaml), as BACKGROUND_QUEUE has.
WORKER_QUEUES = tuple(queue for queue in QUEUES if queue not in (MAIL_QUEUE, LINKS.queue))


def register_actors(
    broker: Broker, *, extra_live_due: ExtraLiveDue | None = None
) -> dict[str, Actor[[int], None]]:
    market = () if extra_live_due is None else _market_kinds(extra_live_due)
    overrides = {kind.actor: kind for kind in market}
    return {kind.actor: overrides.get(kind.actor, kind).make_actor(broker) for kind in KINDS}
