from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from dramatiq import Actor, Broker

from pyracast.background.actor import job_actor
from pyracast.forecasts.revalidation import deliver_revalidation
from pyracast.forecasts.runtime import deliver
from pyracast.metering.acquisition import acquire_meter_period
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
from pyracast.method_forecasts.background_admission import (
    admit_background_projection,
    admit_production,
    admit_production_import,
    mark_background_served,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open
from pyracast.method_forecasts.outage_runtime import deliver_outage_detection
from pyracast.method_forecasts.projection_priority import projection_priorities
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.stop_judgement_runtime import deliver_stop_judgement
from pyracast.method_forecasts.weather_history_delivery import deliver_weather_feed
from pyracast.notifications.runtime import deliver_notification, deliver_outbound_mail
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.plants.publication import PUBLICATION
from pyracast.plants.runtime import deliver_calibration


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
COLLECTION = JobKind(
    "collect_forecast", "default", partial(deliver, hooks=PUBLICATION), priority=10
)
CALIBRATION = JobKind("calibrate_plant", "calibration", deliver_calibration, priority=40)
REMINDER = JobKind("send_forecast_reminder", MAIL_QUEUE, deliver_notification, priority=50)
OUTBOUND_MAIL = JobKind("send_outbound_mail", MAIL_QUEUE, deliver_outbound_mail, priority=10)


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
            partial(acquire_meter_period, admit=admit_production, extra_live_due=extra_live_due),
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
REVALIDATION = JobKind("revalidate_provider_account", "default", deliver_revalidation, priority=40)
MORNING_WEATHER = JobKind(
    "collect_morning_weather", "method", deliver_morning_opportunity, priority=10
)
METHOD_ISSUE = JobKind("issue_method_forecast", "method", deliver_method_issue, priority=10)
FORECAST_UPDATE_FORWARD = JobKind(
    "update_forecast_forward", "method", deliver_forecast_update, priority=20
)
FORECAST_UPDATE = JobKind(
    "update_forecast_background", "retrospective", deliver_forecast_update, priority=75
)
RETROSPECTIVE_UNIT = JobKind(
    "compute_retrospective_unit", "retrospective", deliver_retrospective_unit, priority=80
)
PRODUCTION_IMPORT = JobKind(
    "import_production_history",
    "retrospective",
    partial(
        deliver_production_import,
        admit_background=admit_production_import,
        mark_served=mark_background_served,
    ),
    priority=80,
)
WEATHER_FEED = JobKind("deliver_weather_feed", "retrospective", deliver_weather_feed, priority=80)
OUTAGE_DETECTION = JobKind("detect_outages", "outages", deliver_outage_detection, priority=60)
STOP_JUDGEMENT = JobKind("judge_stops", "outages", deliver_stop_judgement, priority=55)
KINDS = (
    COLLECTION,
    CALIBRATION,
    REMINDER,
    OUTBOUND_MAIL,
    *MARKET_KINDS,
    REVALIDATION,
    MORNING_WEATHER,
    METHOD_ISSUE,
    FORECAST_UPDATE_FORWARD,
    FORECAST_UPDATE,
    RETROSPECTIVE_UNIT,
    WEATHER_FEED,
    PRODUCTION_IMPORT,
    STOP_JUDGEMENT,
    OUTAGE_DETECTION,
)
QUEUES = tuple(dict.fromkeys(kind.queue for kind in KINDS))
# The mail queue has a worker service of its own (deploy/compose.yaml).
WORKER_QUEUES = tuple(queue for queue in QUEUES if queue != MAIL_QUEUE)


def register_actors(
    broker: Broker, *, extra_live_due: ExtraLiveDue | None = None
) -> dict[str, Actor[[int], None]]:
    market = () if extra_live_due is None else _market_kinds(extra_live_due)
    overrides = {kind.actor: kind for kind in market}
    return {kind.actor: overrides.get(kind.actor, kind).make_actor(broker) for kind in KINDS}


# A message the previous release queued for a job this one no longer has: without an actor of its
# name Dramatiq logs an error and keeps it as a dead letter for a week.
REMOVED_JOBS = (("evaluate_outage_shadow", "outages"),)


def drop_removed_jobs(broker: Broker) -> None:
    def drop(*_args: object, **_kwargs: object) -> None:
        return None

    for actor, queue in REMOVED_JOBS:
        Actor(drop, broker=broker, actor_name=actor, queue_name=queue, priority=0, options={})
