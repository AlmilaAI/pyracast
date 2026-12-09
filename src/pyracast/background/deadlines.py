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
# 90 days of quarter-hour samples fit in 8.4 s on a development workstation (2026-11-20); the
# host is taken as up to 3.5 times slower.
CALIBRATION_FIT = timedelta(seconds=30)
PROVIDER_REQUEST = timedelta(seconds=HTTP_BODY_SECONDS + HTTP_READ_SECONDS)
# The last moment after its start at which a job may send a provider request: the request and the
# commit after it still end before the time limit.
LAST_REQUEST_START = TIME_LIMIT - PROVIDER_REQUEST - timedelta(seconds=DATABASE_STATEMENT_SECONDS)
# A mail actor ends its exchange and records the outcome within this after its transmit marker,
# which is never later than its lease; the host waits this long past a lease before a stop.
MAIL_EXCHANGE = timedelta(minutes=5)
# One mail command and its answer, each bounded by the socket timeout.
MAIL_ROUND_TRIP = timedelta(seconds=2 * MAIL_SOCKET_SECONDS)
# What may follow DATA: the content and its answer, a reset after a refusal, and QUIT.
MAIL_CONTENT_EXCHANGE = 3 * MAIL_ROUND_TRIP
# The outcome is stored by one transaction of at most two statements.
MAIL_OUTCOME_RECORDING = timedelta(seconds=2 * DATABASE_STATEMENT_SECONDS)
# A transport ends one exchange within this of the start of its transmit authorization; one round
# trip is left for the step under way when it runs out.
MAIL_TRANSPORT_EXCHANGE = MAIL_EXCHANGE - MAIL_OUTCOME_RECORDING - MAIL_ROUND_TRIP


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
    "collect_forecast": ActorBound(LEASE, TIME_LIMIT),
    "issue_method_forecast": ActorBound(LEASE, TIME_LIMIT),
    "compute_retrospective_unit": ActorBound(LEASE, TIME_LIMIT),
    "load_weather_history": ActorBound(LEASE, TIME_LIMIT),
    "detect_outages": ActorBound(LEASE, TIME_LIMIT),
    "evaluate_outage_shadow": ActorBound(LEASE, TIME_LIMIT),
    "look_up_eic": ActorBound(LEASE, TIME_LIMIT),
    "refresh_settlement_directory": ActorBound(LEASE, TIME_LIMIT),
    "collect_epias": ActorBound(LEASE, TIME_LIMIT),
    "collect_first_kgup": ActorBound(LEASE, TIME_LIMIT),
    "discover_first_kgup": ActorBound(LEASE, TIME_LIMIT),
    "calibrate_plant": ActorBound(LEASE, TIME_LIMIT),
    "revalidate_provider_account": ActorBound(LEASE, TIME_LIMIT),
    "send_forecast_reminder": ActorBound(LEASE, None),
    "send_outbound_mail": ActorBound(LEASE, None),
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
