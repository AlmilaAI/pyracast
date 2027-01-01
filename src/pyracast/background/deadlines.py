import math
from dataclasses import dataclass
from datetime import timedelta

HTTP_CONNECT_SECONDS = 5
HTTP_READ_SECONDS = 20
# A whole answer, checked after each socket read: httpx bounds only the reads.
HTTP_BODY_SECONDS = 30
MAIL_SOCKET_SECONDS = 15
BROKER_SOCKET_SECONDS = 5
BROKER_CALL_SECONDS = 10
WAKE_BROKER_SOCKET_SECONDS = 1
WAKE_BROKER_CALL_SECONDS = 2
BROKER_HEARTBEAT_SECONDS = 30
DATABASE_CONNECT_SECONDS = 5
DATABASE_LOCK_SECONDS = 5
DATABASE_STATEMENT_SECONDS = 60
# A live peer's kernel answers a keepalive probe at once; only a gone peer misses them all.
DATABASE_KEEPALIVE_IDLE_SECONDS = 15
DATABASE_KEEPALIVE_INTERVAL_SECONDS = 5
DATABASE_KEEPALIVE_COUNT = 3
DATABASE_DEAD_PEER_SECONDS = (
    DATABASE_KEEPALIVE_IDLE_SECONDS + DATABASE_KEEPALIVE_INTERVAL_SECONDS * DATABASE_KEEPALIVE_COUNT
)
# Longer than any pause between two statements of one request or job transaction.
DATABASE_IDLE_IN_TRANSACTION_SECONDS = 120

LEASE = timedelta(minutes=5)
# Dramatiq interrupts a thread only between bytecodes: after its limit the actor can still wait
# one blocking call, at most a statement, before it stops. It must be gone before its lease ends.
LEASE_MARGIN = timedelta(seconds=DATABASE_STATEMENT_SECONDS + 30)
TIME_LIMIT = LEASE - LEASE_MARGIN
# A message can wait behind one leased job before the shared worker claims it.
DISPATCH_RESERVATION = TIME_LIMIT + LEASE_MARGIN
PROVIDER_REQUEST = timedelta(seconds=HTTP_BODY_SECONDS + HTTP_READ_SECONDS)
# The last moment after its start at which a job may send a provider request: the request and the
# commit after it still end before the time limit.
LAST_REQUEST_START = TIME_LIMIT - PROVIDER_REQUEST - timedelta(seconds=DATABASE_STATEMENT_SECONDS)
# A mail actor past its transmit marker finishes its exchange, bounded per socket operation. A
# liveness figure only: a sender past it counts as stuck, never as safe to stop.
MAIL_EXCHANGE = timedelta(minutes=5)


@dataclass(frozen=True)
class ActorBound:
    lease: timedelta
    # None: never interrupted, because a send stopped after its transmit marker has no outcome.
    time_limit: timedelta | None

    @property
    def longest_run(self) -> timedelta:
        if self.time_limit is None:
            return self.lease + MAIL_EXCHANGE
        return self.time_limit + LEASE_MARGIN


ACTORS: dict[str, ActorBound] = {
    "collect_morning_weather": ActorBound(LEASE, TIME_LIMIT),
    "check_weather_access": ActorBound(LEASE, TIME_LIMIT),
    "issue_method_forecast": ActorBound(LEASE, TIME_LIMIT),
    "update_forecast_forward": ActorBound(LEASE, TIME_LIMIT),
    "update_forecast_background": ActorBound(LEASE, TIME_LIMIT),
    "prepare_forecast_past": ActorBound(LEASE, TIME_LIMIT),
    "compute_retrospective_unit": ActorBound(LEASE, TIME_LIMIT),
    "import_production_history": ActorBound(LEASE, TIME_LIMIT),
    "deliver_weather_feed": ActorBound(LEASE, TIME_LIMIT),
    # It holds no lease and has a thread of its own; the German run may take seven minutes.
    "collect_centre_run": ActorBound(2 * LEASE, 2 * LEASE - LEASE_MARGIN),
    "collect_country_run": ActorBound(LEASE, TIME_LIMIT),
    "read_dollar_rates": ActorBound(LEASE, TIME_LIMIT),
    "judge_stops": ActorBound(LEASE, TIME_LIMIT),
    "acquire_meter_period": ActorBound(LEASE, TIME_LIMIT),
    "refresh_market_directory": ActorBound(LEASE, TIME_LIMIT),
    "collect_market_price": ActorBound(LEASE, TIME_LIMIT),
    "collect_plant_links": ActorBound(LEASE, TIME_LIMIT),
    "collect_epias": ActorBound(LEASE, TIME_LIMIT),
    "collect_official_publication": ActorBound(LEASE, TIME_LIMIT),
    "collect_first_kgup": ActorBound(LEASE, TIME_LIMIT),
    "discover_first_kgup": ActorBound(LEASE, TIME_LIMIT),
    "send_forecast_reminder": ActorBound(LEASE, None),
    "send_outbound_mail": ActorBound(LEASE, None),
    # Cut after its marker it ends as "not known": it may not hold the worker of the forecasts.
    "send_outreach_mail": ActorBound(LEASE, TIME_LIMIT),
}
DRAIN = max(bound.longest_run for bound in ACTORS.values())
# deploy/compose.yaml and the release scripts stop the background services within this.
STOP_GRACE = DRAIN + timedelta(minutes=1)
# A worker thread busy past its actor's longest run plus this has hung: one more blocking call,
# at most a statement, has had time to end.
WORKER_LIVENESS_SLACK = timedelta(seconds=60)
DISPATCH_POLL_SECONDS = 30.0
HEARTBEAT_LAG = timedelta(minutes=5)
# deploy/compose.yaml checks the dispatcher's heartbeat and the workers' busy records at this
# interval and marks a container unhealthy after this many failed checks in a row.
BACKGROUND_HEALTH_INTERVAL = timedelta(seconds=60)
BACKGROUND_HEALTH_RETRIES = 3
# The dispatcher renews its heartbeat only after the broker answered on a live or fresh
# connection, so its container is unhealthy, for the watchdog to restart, at most this long after
# the broker stops answering.
BROKER_OUTAGE_RESTART = HEARTBEAT_LAG + BACKGROUND_HEALTH_RETRIES * BACKGROUND_HEALTH_INTERVAL
PUBLISH_BATCH = 100
QUEUE_DEPTH_LIMIT = 10 * PUBLISH_BATCH


def time_limit_ms(name: str) -> float:
    limit = ACTORS[name].time_limit
    return math.inf if limit is None else limit.total_seconds() * 1000
