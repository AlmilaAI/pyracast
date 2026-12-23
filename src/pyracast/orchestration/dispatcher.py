import logging
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from itertools import chain, cycle
from pathlib import Path

from django.core.management.base import CommandError
from django.db import close_old_connections
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.broker import make_broker
from pyracast.background.failures import (
    ItemsFailedError,
    PhaseOutcome,
    broker_answers,
    log_failure,
    publish_after_scheduling,
    published_count,
    queue_full,
    run_steps,
)
from pyracast.forecasts.models import DispatcherStatus
from pyracast.forecasts.revalidation import dispatch_revalidations
from pyracast.forecasts.runtime import dispatch_collections
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.jobs import (
    WithdrawalProjectionContext,
    expire_meter_jobs,
    pending_epias_ids,
    reconcile_completed_meter_jobs,
    release_epias_dispatch,
    reserve_epias_dispatch,
    withdrawal_projection_context,
)
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_prices import watch_market_prices
from pyracast.metering.market_priority import ExtraLiveDue
from pyracast.metering.official_schedule_discovery import enqueue_discovery
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.metering.periods import reconcile_pending_meter_publications
from pyracast.metering.scheduler import SWEEP_TURNS, enqueue_due_epias_jobs
from pyracast.method_forecasts.access_probe import dispatch_access_probe
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    background_projections_allowed,
)
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from pyracast.method_forecasts.outage_runtime import dispatch_outage_detection
from pyracast.method_forecasts.projection_priority import projection_priorities
from pyracast.method_forecasts.scheduler import awaiting_method_issue, dispatch_method_issues
from pyracast.method_forecasts.stop_judgement_runtime import dispatch_stop_judgements
from pyracast.notifications.outbox import requested_mail
from pyracast.notifications.runtime import dispatch_notifications, publish_outbound_mail
from pyracast.orchestration.background import (
    BackgroundActors,
    BackgroundRefill,
    dispatch_background,
    dispatch_forward_forecast_updates,
)
from pyracast.orchestration.kinds import (
    CALIBRATION,
    COLLECTION,
    FORECAST_UPDATE,
    FORECAST_UPDATE_FORWARD,
    MARKET_KINDS,
    METER_ACQUISITION,
    METERING,
    METHOD_ISSUE,
    MORNING_WEATHER,
    OUTAGE_DETECTION,
    OUTBOUND_MAIL,
    PRODUCTION_IMPORT,
    REMINDER,
    RETROSPECTIVE_UNIT,
    REVALIDATION,
    STOP_JUDGEMENT,
    WEATHER_ACCESS,
    WEATHER_FEED,
    register_actors,
)
from pyracast.orchestration.onboarding import reconcile_production
from pyracast.orchestration.reconcile import reconcile
from pyracast.orchestration.restore_hold import standing_hold
from pyracast.plants.runtime import dispatch_calibrations
from pyracast.purge_warning import warn_before_purge
from pyracast.retention import RETENTION
from pyracast.shutdown import ShutdownRequest
from pyracast.trash import purge_expired

logger = logging.getLogger(__name__)
# Mail waits for a code in an open browser, so it is published between the regular cycles too.
MAIL_TICK_SECONDS = 2.0
Phase = tuple[str, Callable[[], PhaseOutcome]]


def record_dispatch_phase(
    phase: str,
    now: datetime,
    error: str = "",
    *,
    duration_ms: int | None = None,
    published: int | None = None,
) -> None:
    values: dict[str, object] = {
        "attempted_at": now,
        "last_error": error,
        "duration_ms": duration_ms,
        "published": published,
    }
    if not error:
        values["succeeded_at"] = now
    if not DispatcherStatus.objects.filter(phase=phase).update(**values):
        DispatcherStatus.objects.update_or_create(phase=phase, defaults=values)


def _published(operation: Callable[[], int]) -> Callable[[], PhaseOutcome]:
    return lambda: PhaseOutcome(published=operation())


def _method(actors: Mapping[str, Actor[[int], None]], now: datetime) -> PhaseOutcome:
    outcome = dispatch_method_issues(
        actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor], now=now
    )
    try:
        published = dispatch_access_probe(actors[WEATHER_ACCESS.actor], now=now)
    except Exception as error:
        log_failure(logger, "weather_access_probe_failed", error)
        close_old_connections()
        return PhaseOutcome(outcome.published, outcome.error or type(error).__name__)
    return PhaseOutcome((outcome.published or 0) + published, outcome.error)


def _collection(
    actor: Actor[[int], None], revalidation_actor: Actor[[int], None], now: datetime
) -> PhaseOutcome:
    outcome = dispatch_collections(actor, now=now, held_back=awaiting_method_issue)
    try:
        published = dispatch_revalidations(revalidation_actor)
    except Exception as error:
        log_failure(logger, "revalidation_publish_failed", error)
        close_old_connections()
        return PhaseOutcome(
            published=outcome.published, error=outcome.error or type(error).__name__
        )
    return PhaseOutcome(published=(outcome.published or 0) + published, error=outcome.error)


def _retention() -> PhaseOutcome:
    now = timezone.now()
    run_steps(
        (
            ("trash", partial(purge_expired, now)),
            ("purge_warnings", partial(warn_before_purge, now)),
            *((entry.rows, partial(entry.run, now)) for entry in RETENTION),
        ),
        logger=logger,
        phase="retention",
    )
    return PhaseOutcome()


def _schedule_market(now: datetime, sweep_turn: int | None = None) -> None:
    failed = 0
    for schedule in (
        partial(reconcile_pending_meter_publications, now),
        partial(reconcile_completed_meter_jobs, now),
        partial(enqueue_due_epias_jobs, now=now, turn=sweep_turn),
        partial(enqueue_official_schedule_jobs, now),
        partial(enqueue_discovery, now),
        partial(expire_meter_jobs, now),
        partial(reconcile_market_directory, now),
        partial(watch_market_prices, now),
        reconcile_production,
    ):
        try:
            schedule()
        except ItemsFailedError as error:
            failed += error.count
            close_old_connections()
        except Exception as error:
            log_failure(logger, "metering_scheduling_failed", error)
            failed += 1
            close_old_connections()
    if failed:
        raise ItemsFailedError(failed)


def _publish_market(
    actors: Mapping[str, Actor[[int], None]],
    now: datetime,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    admission: CycleAdmission | None = None,
) -> int:
    if queue_full(actors[METERING.actor], logger):
        return 0
    live_due = morning_opportunity_open if extra_live_due is None else extra_live_due
    published = 0
    if chosen := reserve(now, extra_live_due=live_due):
        kind, work_id = chosen
        actors[kind].send(work_id)
        published += 1
    context: WithdrawalProjectionContext | None = None

    def get_context() -> WithdrawalProjectionContext:
        nonlocal context
        if context is None:
            context = (
                admission.withdrawal_context()
                if admission is not None
                else withdrawal_projection_context(now)
            )
        return context

    def allow_background() -> bool:
        if admission is not None:
            return admission.background_projections_allowed(now, extra_live_due=live_due)
        return background_projections_allowed(now, extra_live_due=live_due)

    for job_id in pending_epias_ids(
        now,
        limit=10,
        include_background=allow_background,
        classify=projection_priorities if admission is None else admission.projection_priorities,
        withdrawal_context=get_context,
    ):
        if not reserve_epias_dispatch(job_id, now, get_context()):
            continue
        try:
            actors[METERING.actor].send(job_id)
        except Exception:
            release_epias_dispatch(job_id, now)
            raise
        published += 1
    return published


def dispatch_epias(
    actors: Mapping[str, Actor[[int], None]],
    *,
    now: datetime,
    extra_live_due: ExtraLiveDue | None = None,
    admission: CycleAdmission | None = None,
    sweep_turn: int | None = None,
) -> int:
    return publish_after_scheduling(
        partial(_schedule_market, now, sweep_turn),
        partial(_publish_market, actors, now, extra_live_due=extra_live_due, admission=admission),
        logger=logger,
        phase="metering",
    )


def _outages(
    judge: Actor[[int], None],
    detector: Actor[[int], None],
    now: datetime,
) -> PhaseOutcome:
    published = 0
    failure = ""
    try:
        check_open_stops(now)
    except Exception as error:
        failure = type(error).__name__
        log_failure(logger, "open_stop_checks_failed", error)
        close_old_connections()
    for dispatch, actor in (
        (dispatch_stop_judgements, judge),
        (dispatch_outage_detection, detector),
    ):
        try:
            published += dispatch(actor, now=now)
        except Exception as error:
            failure = failure or type(error).__name__
            log_failure(logger, "outage_publish_failed", error, actor=actor.actor_name)
            close_old_connections()
    return PhaseOutcome(published=published, error=failure)


def _background_actors(actors: Mapping[str, Actor[[int], None]]) -> BackgroundActors:
    return {
        BackgroundKind.PRODUCTION_IMPORT: actors[PRODUCTION_IMPORT.actor],
        BackgroundKind.WEATHER: actors[WEATHER_FEED.actor],
        BackgroundKind.PRODUCTION: actors[METER_ACQUISITION.actor],
        BackgroundKind.FORECAST_UPDATE: actors[FORECAST_UPDATE.actor],
        BackgroundKind.PAST_DAY: actors[RETROSPECTIVE_UNIT.actor],
    }


def phases(
    actors: Mapping[str, Actor[[int], None]], now: datetime, *, sweep_turn: int | None = None
) -> tuple[Phase, ...]:
    admission = CycleAdmission(now)
    return (
        ("method", partial(_method, actors, now)),
        (
            "notifications",
            _published(
                partial(
                    dispatch_notifications,
                    actors[REMINDER.actor],
                    actors[OUTBOUND_MAIL.actor],
                    now=now,
                )
            ),
        ),
        (
            "collection",
            partial(_collection, actors[COLLECTION.actor], actors[REVALIDATION.actor], now),
        ),
        ("calibration", _published(partial(dispatch_calibrations, actors[CALIBRATION.actor]))),
        ("retention", _retention),
        (
            "metering",
            _published(
                partial(
                    dispatch_epias,
                    {kind.actor: actors[kind.actor] for kind in MARKET_KINDS},
                    now=now,
                    admission=admission,
                    sweep_turn=sweep_turn,
                )
            ),
        ),
        ("reconcile", partial(reconcile, now, admission=admission)),
        (
            "background",
            _published(
                lambda: (
                    (
                        0
                        if admission.ready_forward_updates is False
                        else dispatch_forward_forecast_updates(
                            actors[FORECAST_UPDATE_FORWARD.actor], now=now, admission=admission
                        )
                    )
                    + dispatch_background(_background_actors(actors), admission=admission)
                )
            ),
        ),
        (
            "outage_detection",
            partial(
                _outages,
                actors[STOP_JUDGEMENT.actor],
                actors[OUTAGE_DETECTION.actor],
                now,
            ),
        ),
    )


def _run_phase(name: str, operation: Callable[[], PhaseOutcome]) -> list[str]:
    started = time.monotonic()
    try:
        close_old_connections()
        outcome = operation()
    except ItemsFailedError as error:
        outcome = PhaseOutcome(
            published=published_count(error), error=f"items_failed:{error.count}"
        )
    except Exception as error:
        log_failure(logger, "dispatch_phase_failed", error, phase=name)
        outcome = PhaseOutcome(published=published_count(error), error=type(error).__name__)
    duration_ms = round((time.monotonic() - started) * 1000)
    logger.info(
        "dispatch_phase_finished phase=%s duration_ms=%s published=%s error=%s",
        name,
        duration_ms,
        outcome.published,
        outcome.error,
    )
    failures = [name] if outcome.error else []
    try:
        close_old_connections()
        record_dispatch_phase(
            name,
            timezone.now(),
            outcome.error,
            duration_ms=duration_ms,
            published=outcome.published,
        )
    except Exception as error:
        failures.append("monitoring")
        log_failure(logger, "dispatch_monitoring_failed", error, phase=name)
    return failures


def dispatch_cycle(
    actors: Mapping[str, Actor[[int], None]], now: datetime, *, sweep_turn: int | None = None
) -> list[str]:
    """Runs every phase once; the names of the failed phases."""
    return [
        failure
        for name, operation in phases(actors, now, sweep_turn=sweep_turn)
        for failure in _run_phase(name, operation)
    ]


def _wait_publishing_mail(
    shutdown: ShutdownRequest, interval: float, publish: Callable[[], object] | None
) -> bool:
    if publish is None:
        return shutdown.wait(interval)
    deadline = time.monotonic() + interval
    while (remaining := deadline - time.monotonic()) > 0:
        if shutdown.wait(min(MAIL_TICK_SECONDS, remaining)):
            return True
        try:
            close_old_connections()
            publish()
        except Exception as error:
            log_failure(logger, "mail_publication_failed", error)
    return False


def _publish_between_cycles(mail: Actor[[int], None], refill: BackgroundRefill) -> None:
    publish_outbound_mail(mail)
    refill()


def _cycle(
    actors: Mapping[str, Actor[[int], None]], *, loop: bool, sweep_turn: int | None
) -> Callable[[], object] | None:
    """One cycle; what the ticks until the next one publish, or None when they may publish
    nothing. While a restore hold stands no phase runs, and only mail a person asked for goes
    out; a hold that cannot be read runs and publishes nothing."""
    mail = actors[OUTBOUND_MAIL.actor]
    try:
        close_old_connections()
        hold = standing_hold()
    except Exception as error:
        log_failure(logger, "restore_hold_unreadable", error)
        if not loop:
            raise CommandError("The restore hold cannot be read.") from error
        return None
    if hold is None:
        failures = dispatch_cycle(actors, timezone.now(), sweep_turn=sweep_turn)
        if failures and not loop:
            raise CommandError("Failed dispatch phase(s): " + ", ".join(failures))
        return partial(_publish_between_cycles, mail, BackgroundRefill(_background_actors(actors)))
    logger.info(
        "dispatch_held_after_restore recovery=%s restored_at=%s",
        hold.recovery,
        hold.restored_at.isoformat(),
    )
    publish = partial(publish_outbound_mail, mail, requested_mail(hold.archive_last_mail_id))
    try:
        publish()
    except Exception as error:
        log_failure(logger, "mail_publication_failed", error)
        if not loop:
            raise CommandError("Mail publication failed while a restore hold stands.") from error
    return publish


def run(shutdown: ShutdownRequest, *, loop: bool, interval: float, heartbeat: Path | None) -> None:
    broker = make_broker()
    # A new process sweeps every feed once, so a restart never lengthens a feed's wait.
    sweep_turns = chain((None,), cycle(range(SWEEP_TURNS)))
    try:
        actors = register_actors(broker)
        while not shutdown.requested:
            # Without a broker answer the heartbeat ages, so the container turns unhealthy
            # within BROKER_OUTAGE_RESTART and the watchdog restarts it.
            if heartbeat is not None and broker_answers(actors[COLLECTION.actor], logger):
                heartbeat.touch()
            publish = _cycle(actors, loop=loop, sweep_turn=next(sweep_turns))
            if not loop or _wait_publishing_mail(shutdown, interval, publish):
                break
    except KeyboardInterrupt:
        pass
    finally:
        broker.close()
