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
from pyracast.method_forecasts.outage_shadow_runtime import deliver_outage_shadow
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
METERING = JobKind(
    "collect_epias",
    "epias",
    partial(
        deliver_epias,
        admit_background=partial(
            admit_background_projection, extra_live_due=morning_opportunity_open
        ),
        classify=projection_priorities,
    ),
    priority=10,
)
METER_ACQUISITION = JobKind(
    "acquire_meter_period",
    METERING.queue,
    partial(acquire_meter_period, admit=admit_production, extra_live_due=morning_opportunity_open),
    priority=10,
)


MARKET_DIRECTORY = JobKind(
    DIRECTORY,
    METERING.queue,
    partial(deliver_market_directory, extra_live_due=morning_opportunity_open),
    priority=10,
)
MARKET_PRICE = JobKind(
    PRICE,
    METERING.queue,
    partial(deliver_market_price, extra_live_due=morning_opportunity_open),
    priority=10,
)
OFFICIAL_PUBLICATION = JobKind(
    "collect_official_publication",
    METERING.queue,
    partial(deliver_official_publication, extra_live_due=morning_opportunity_open),
    priority=10,
)
OFFICIAL_SCHEDULE = JobKind(
    ACTOR,
    METERING.queue,
    partial(deliver_official_schedule, extra_live_due=morning_opportunity_open),
    priority=10,
)
OFFICIAL_SCHEDULE_DISCOVERY = JobKind(
    DISCOVERY_ACTOR,
    METERING.queue,
    partial(deliver_official_schedule_discovery, extra_live_due=morning_opportunity_open),
    priority=10,
)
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
OUTAGE_SHADOW = JobKind("evaluate_outage_shadow", "outages", deliver_outage_shadow, priority=60)
STOP_JUDGEMENT = JobKind("judge_stops", "outages", deliver_stop_judgement, priority=55)
MARKET_KINDS = (
    METERING,
    METER_ACQUISITION,
    MARKET_DIRECTORY,
    OFFICIAL_SCHEDULE,
    OFFICIAL_PUBLICATION,
    OFFICIAL_SCHEDULE_DISCOVERY,
    MARKET_PRICE,
)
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
    OUTAGE_SHADOW,
)
QUEUES = tuple(dict.fromkeys(kind.queue for kind in KINDS))
# The mail queue has a worker service of its own (deploy/compose.yaml).
WORKER_QUEUES = tuple(queue for queue in QUEUES if queue != MAIL_QUEUE)


def _market_deliver(extra_live_due: ExtraLiveDue) -> dict[str, Callable[[int], None]]:
    return {
        METERING.actor: partial(
            deliver_epias,
            admit_background=partial(admit_background_projection, extra_live_due=extra_live_due),
            classify=projection_priorities,
        ),
        METER_ACQUISITION.actor: partial(
            acquire_meter_period, admit=admit_production, extra_live_due=extra_live_due
        ),
        MARKET_DIRECTORY.actor: partial(deliver_market_directory, extra_live_due=extra_live_due),
        MARKET_PRICE.actor: partial(deliver_market_price, extra_live_due=extra_live_due),
        OFFICIAL_PUBLICATION.actor: partial(
            deliver_official_publication, extra_live_due=extra_live_due
        ),
        OFFICIAL_SCHEDULE.actor: partial(deliver_official_schedule, extra_live_due=extra_live_due),
        OFFICIAL_SCHEDULE_DISCOVERY.actor: partial(
            deliver_official_schedule_discovery, extra_live_due=extra_live_due
        ),
    }


def register_actors(
    broker: Broker, *, extra_live_due: ExtraLiveDue | None = None
) -> dict[str, Actor[[int], None]]:
    overrides = _market_deliver(extra_live_due) if extra_live_due is not None else {}
    actors = {}
    for kind in KINDS:
        if (deliver_job := overrides.get(kind.actor)) is not None:
            kind = JobKind(kind.actor, kind.queue, deliver_job, kind.priority)
        actors[kind.actor] = kind.make_actor(broker)
    return actors
