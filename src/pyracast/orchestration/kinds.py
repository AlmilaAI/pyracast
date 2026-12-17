from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from dramatiq import Actor, Broker

from pyracast.background.actor import job_actor
from pyracast.forecasts.revalidation import deliver_revalidation
from pyracast.forecasts.runtime import deliver
from pyracast.metering.market_directory import deliver_market_directory
from pyracast.metering.market_priority import DIRECTORY, ExtraLiveDue
from pyracast.metering.official_publication_runtime import deliver_official_publication
from pyracast.metering.official_schedule_discovery import (
    DISCOVERY_ACTOR,
    deliver_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import ACTOR, deliver_official_schedule
from pyracast.metering.runtime import deliver_epias
from pyracast.method_forecasts.background_admission import (
    admit_production,
    admit_production_import,
    mark_background_served,
)
from pyracast.method_forecasts.outage_runtime import deliver_outage_detection
from pyracast.method_forecasts.outage_shadow_runtime import deliver_outage_shadow
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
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

    def make_actor(self, broker: Broker) -> Actor[[int], None]:
        return job_actor(broker, self.actor, self.queue, self.deliver)


MAIL_QUEUE = "notifications"
COLLECTION = JobKind("collect_forecast", "default", partial(deliver, hooks=PUBLICATION))
CALIBRATION = JobKind("calibrate_plant", "calibration", deliver_calibration)
REMINDER = JobKind("send_forecast_reminder", MAIL_QUEUE, deliver_notification)
OUTBOUND_MAIL = JobKind("send_outbound_mail", MAIL_QUEUE, deliver_outbound_mail)
METERING = JobKind(
    "collect_epias", "epias", partial(deliver_epias, admit_background=admit_production)
)


MARKET_DIRECTORY = JobKind(DIRECTORY, METERING.queue, deliver_market_directory)
OFFICIAL_PUBLICATION = JobKind(
    "collect_official_publication", METERING.queue, deliver_official_publication
)
OFFICIAL_SCHEDULE = JobKind(ACTOR, METERING.queue, deliver_official_schedule)
OFFICIAL_SCHEDULE_DISCOVERY = JobKind(
    DISCOVERY_ACTOR, METERING.queue, deliver_official_schedule_discovery
)
REVALIDATION = JobKind("revalidate_provider_account", "default", deliver_revalidation)
METHOD_ISSUE = JobKind("issue_method_forecast", "method", deliver_method_issue)
RETROSPECTIVE_UNIT = JobKind(
    "compute_retrospective_unit", "retrospective", deliver_retrospective_unit
)
PRODUCTION_IMPORT = JobKind(
    "import_production_history",
    "retrospective",
    partial(
        deliver_production_import,
        admit_background=admit_production_import,
        mark_served=mark_background_served,
    ),
)
WEATHER_FEED = JobKind("deliver_weather_feed", "retrospective", deliver_weather_feed)
OUTAGE_DETECTION = JobKind("detect_outages", "outages", deliver_outage_detection)
OUTAGE_SHADOW = JobKind("evaluate_outage_shadow", "outages", deliver_outage_shadow)
MARKET_KINDS = (
    METERING,
    MARKET_DIRECTORY,
    OFFICIAL_SCHEDULE,
    OFFICIAL_PUBLICATION,
    OFFICIAL_SCHEDULE_DISCOVERY,
)
KINDS = (
    COLLECTION,
    CALIBRATION,
    REMINDER,
    OUTBOUND_MAIL,
    *MARKET_KINDS,
    REVALIDATION,
    METHOD_ISSUE,
    RETROSPECTIVE_UNIT,
    WEATHER_FEED,
    PRODUCTION_IMPORT,
    OUTAGE_DETECTION,
    OUTAGE_SHADOW,
)
QUEUES = tuple(dict.fromkeys(kind.queue for kind in KINDS))
# The mail queue has a worker service of its own (deploy/compose.yaml).
WORKER_QUEUES = tuple(queue for queue in QUEUES if queue != MAIL_QUEUE)


def register_actors(
    broker: Broker, *, extra_live_due: ExtraLiveDue | None = None
) -> dict[str, Actor[[int], None]]:
    actors = {}
    for kind in KINDS:
        if extra_live_due is not None and kind in (METERING, MARKET_DIRECTORY):
            deliver_job = (
                partial(
                    deliver_epias, admit_background=admit_production, extra_live_due=extra_live_due
                )
                if kind == METERING
                else partial(deliver_market_directory, extra_live_due=extra_live_due)
            )
            kind = JobKind(kind.actor, kind.queue, deliver_job)
        actors[kind.actor] = kind.make_actor(broker)
    return actors
