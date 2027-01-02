import logging
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from itertools import chain, cycle
from pathlib import Path
from uuid import uuid4

import structlog
from django.conf import settings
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
from pyracast.incidents.stop_decisions import settle_unseen_stop_questions
from pyracast.links.runtime import dispatch as dispatch_links
from pyracast.log_context import scoped_context
from pyracast.market_rules.dollar_rates import dispatch_dollar_rates
from pyracast.market_rules.months import MonthRefresh
from pyracast.market_rules.publication import publish as publish_market_rules
from pyracast.metering.directory_reconcile import (
    reconcile_market_directory,
    reconcile_pending_proposals,
)
from pyracast.metering.final_plans import seed_final_plans
from pyracast.metering.jobs import (
    expire_meter_jobs,
    pending_epias_ids,
    reconcile_completed_meter_jobs,
    release_epias_dispatch,
    reserve_epias_dispatch,
)
from pyracast.metering.market_admission import reserve, withdraw_reservation
from pyracast.metering.market_prices import watch_market_prices
from pyracast.metering.market_priority import ExtraLiveDue
from pyracast.metering.official_schedule_discovery import enqueue_discovery
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.metering.official_schedules import set_unseen_plan_bases
from pyracast.metering.periods import reconcile_pending_meter_publications
from pyracast.metering.scheduler import (
    SWEEP_TURNS,
    enqueue_due_epias_jobs,
    follow_the_first_past_day,
)
from pyracast.method_forecasts import past_schedule
from pyracast.method_forecasts.access_probe import dispatch_access_probe
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    background_projections_allowed,
    country_run_pause,
)
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops
from pyracast.method_forecasts.scheduler import dispatch_method_issues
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
    CENTRE_RUN,
    COUNTRY_RUN,
    DOLLAR_RATES,
    FORECAST_UPDATE,
    FORECAST_UPDATE_FORWARD,
    KEPT_PAST,
    LINKS,
    MARKET_KINDS,
    METERING,
    METHOD_ISSUE,
    MORNING_WEATHER,
    OUTBOUND_MAIL,
    OUTREACH_MAIL,
    PRODUCTION_IMPORT,
    REMINDER,
    RETROSPECTIVE_UNIT,
    STOP_JUDGEMENT,
    WEATHER_ACCESS,
    WEATHER_FEED,
    register_actors,
)
from pyracast.orchestration.models import DispatcherStatus
from pyracast.orchestration.onboarding import reconcile_production
from pyracast.orchestration.reconcile import reconcile
from pyracast.orchestration.restore_hold import standing_hold
from pyracast.outreach.runtime import publish_outreach_mail
from pyracast.purge_warning import warn_before_purge
from pyracast.retention import RETENTION
from pyracast.shutdown import ShutdownRequest
from pyracast.weather_centres.collection import dispatch_centre_run
from pyracast.weather_centres.country_runs import dispatch_country_run
from pyracast.workspace_deletion import purge_bin

logger = logging.getLogger(__name__)
structured_logger = structlog.stdlib.get_logger(__name__)
# Mail waits for a code in an open browser, so it is published between the regular cycles too.
MAIL_TICK_SECONDS = 2.0
_month_refresh = MonthRefresh()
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
    past = ""
    try:
        # Before the first forecast of a new plant, which must not learn from them.
        enter_past_price_stops(now)
    except Exception as error:
        past = type(error).__name__
        log_failure(logger, "past_price_stops_failed", error)
        close_old_connections()
    outcome = dispatch_method_issues(
        actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor], now=now
    )
    outcome = PhaseOutcome(outcome.published, outcome.error or past)
    try:
        published = dispatch_access_probe(actors[WEATHER_ACCESS.actor], now=now)
    except Exception as error:
        log_failure(logger, "weather_access_probe_failed", error)
        close_old_connections()
        return PhaseOutcome(outcome.published, outcome.error or type(error).__name__)
    return PhaseOutcome((outcome.published or 0) + published, outcome.error)


def _retention() -> PhaseOutcome:
    now = timezone.now()
    run_steps(
        (
            ("trash", partial(purge_bin, now)),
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
        publish_market_rules,
        partial(reconcile_pending_meter_publications, now),
        partial(reconcile_completed_meter_jobs, now),
        partial(follow_the_first_past_day, now),
        partial(enqueue_due_epias_jobs, now=now, turn=sweep_turn),
        partial(enqueue_official_schedule_jobs, now),
        partial(enqueue_discovery, now),
        set_unseen_plan_bases,
        partial(expire_meter_jobs, now),
        partial(reconcile_market_directory, now),
        partial(watch_market_prices, now),
        partial(seed_final_plans, now),
        reconcile_production,
        partial(_month_refresh.run, now),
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


def _publish_projections(
    actors: Mapping[str, Actor[[int], None]],
    now: datetime,
    *,
    include_background: bool | Callable[[], bool],
    admission: CycleAdmission,
) -> int:
    published = 0
    withdrawn_editions = admission.withdrawn_editions
    for job_id in pending_epias_ids(
        now,
        limit=10,
        include_background=include_background,
        classify=admission.projection_priorities,
        withdrawn_editions=withdrawn_editions,
    ):
        if not reserve_epias_dispatch(job_id, now, withdrawn_editions()):
            continue
        try:
            actors[METERING.actor].send(job_id)
        except Exception:
            release_epias_dispatch(job_id, now)
            raise
        published += 1
    return published


def _hand_over_market_job(
    actors: Mapping[str, Actor[[int], None]], now: datetime, extra_live_due: ExtraLiveDue
) -> int:
    chosen = reserve(now, extra_live_due=extra_live_due)
    if chosen is None:
        return 0
    kind, work_id = chosen
    try:
        actors[kind].send(work_id)
    except Exception:
        withdraw_reservation(kind, work_id, now)
        raise
    return 1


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
    active_admission = admission or CycleAdmission(now)

    def allow_background() -> bool:
        if admission is not None:
            return admission.background_projections_allowed(now, extra_live_due=live_due)
        return background_projections_allowed(now, extra_live_due=live_due)

    # Ready projections enter the single-threaded epias queue ahead of any meter batch.
    published = _publish_projections(
        actors,
        now,
        include_background=allow_background,
        admission=active_admission,
    )
    return published + _hand_over_market_job(actors, now, live_due)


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


def _outages(judge: Actor[[int], None], now: datetime) -> PhaseOutcome:
    published = 0
    failure = ""
    for event, step in (
        ("price_stops_failed", enter_price_stops),
        ("open_stop_checks_failed", check_open_stops),
        ("stop_question_settling_failed", settle_unseen_stop_questions),
    ):
        try:
            step(now)
        except Exception as error:
            failure = failure or type(error).__name__
            log_failure(logger, event, error)
            close_old_connections()
    try:
        published = dispatch_stop_judgements(judge, now=now)
    except Exception as error:
        failure = failure or type(error).__name__
        log_failure(logger, "outage_publish_failed", error, actor=judge.actor_name)
        close_old_connections()
    return PhaseOutcome(published=published, error=failure)


def _background_actors(actors: Mapping[str, Actor[[int], None]]) -> BackgroundActors:
    return {
        BackgroundKind.PRODUCTION_IMPORT: actors[PRODUCTION_IMPORT.actor],
        BackgroundKind.WEATHER: actors[WEATHER_FEED.actor],
        BackgroundKind.FORECAST_UPDATE: actors[FORECAST_UPDATE.actor],
        BackgroundKind.PAST_DAY: actors[RETROSPECTIVE_UNIT.actor],
        BackgroundKind.KEPT_PAST: actors[KEPT_PAST.actor],
    }


def _background(
    actors: Mapping[str, Actor[[int], None]], admission: CycleAdmission, now: datetime
) -> PhaseOutcome:
    """Each part goes on although another one fails."""

    def forward_updates() -> int:
        if admission.ready_forward_updates is False:
            return 0
        return dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=now)

    def kept_pasts() -> int:
        past_schedule.wake(now)
        return 0

    def weather_runs() -> int:
        return dispatch_centre_run(actors[CENTRE_RUN.actor], now=now) or dispatch_country_run(
            actors[COUNTRY_RUN.actor],
            now=now,
            pause=partial(country_run_pause, admission=admission),
        )

    published = 0
    failure = ""
    parts: dict[str, Callable[[], int]] = {
        "forward_updates": forward_updates,
        "kept_pasts": kept_pasts,
        "work": partial(dispatch_background, _background_actors(actors), admission=admission),
        "weather_runs": weather_runs,
        "dollar_rates": partial(dispatch_dollar_rates, actors[DOLLAR_RATES.actor], now=now),
    }
    if settings.PYRACAST_PLANT_LINKS:
        parts["links"] = partial(dispatch_links, actors[LINKS.actor], now)
    for name, part in parts.items():
        try:
            published += part()
        except Exception as error:
            failure = failure or type(error).__name__
            log_failure(logger, "background_part_failed", error, part=name)
            close_old_connections()
    return PhaseOutcome(published, failure)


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
        ("background", partial(_background, actors, admission, now)),
        ("outage_detection", partial(_outages, actors[STOP_JUDGEMENT.actor], now)),
    )


def _run_phase(name: str, operation: Callable[[], PhaseOutcome]) -> list[str]:
    with scoped_context(phase=name):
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
        structured_logger.info(
            "dispatch_phase_finished",
            phase=name,
            duration_ms=duration_ms,
            published=outcome.published,
            error=outcome.error,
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
    with scoped_context(cycle_id=uuid4().hex[:12]):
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


def _publish_market_turn(actors: Mapping[str, Actor[[int], None]]) -> None:
    if queue_full(actors[METERING.actor], logger):
        return
    now = timezone.now()
    _publish_projections(actors, now, include_background=False, admission=CycleAdmission(now))
    _hand_over_market_job(actors, now, morning_opportunity_open)


class MarketTurns:
    """The market's turns between two cycles. A failed turn is tried once more, then left to the
    next cycle: a broker that stays away would get a stream of attempts, copies and error lines."""

    def __init__(self, actors: Mapping[str, Actor[[int], None]], *, failed: bool) -> None:
        self._actors = actors
        self._failures = int(failed)

    def __call__(self) -> None:
        if self._failures > 1:
            return
        self._failures += 1
        _publish_market_turn(self._actors)
        self._failures = 0


def _publish_between_cycles(
    actors: Mapping[str, Actor[[int], None]], refill: BackgroundRefill, market: Callable[[], None]
) -> None:
    publish_outbound_mail(actors[OUTBOUND_MAIL.actor])
    for event, step in (
        (
            "forward_forecast_update_between_cycles_failed",
            partial(dispatch_forward_forecast_updates, actors[FORECAST_UPDATE_FORWARD.actor]),
        ),
        (
            "proposal_reconcile_between_cycles_failed",
            lambda: reconcile_pending_proposals(timezone.now()),
        ),
        ("production_reconcile_between_cycles_failed", reconcile_production),
        ("market_turn_between_cycles_failed", market),
    ):
        try:
            step()
        except Exception as error:
            log_failure(logger, event, error)
            close_old_connections()
    refill()
    publish_outreach_mail(actors[OUTREACH_MAIL.actor])


def _cycle(
    actors: Mapping[str, Actor[[int], None]], *, loop: bool, sweep_turn: int | None
) -> Callable[[], object] | None:
    """One cycle; what the ticks until the next one publish, or None when they may publish
    nothing. While a restore hold stands no phase runs, and only mail a person asked for goes
    out; a hold that cannot be read runs and publishes nothing."""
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
        return partial(
            _publish_between_cycles,
            actors,
            BackgroundRefill(_background_actors(actors)),
            MarketTurns(actors, failed="metering" in failures),
        )
    logger.info(
        "dispatch_held_after_restore recovery=%s restored_at=%s",
        hold.recovery,
        hold.restored_at.isoformat(),
    )
    publish = partial(
        publish_outbound_mail,
        actors[OUTBOUND_MAIL.actor],
        requested_mail(hold.archive_last_mail_id),
    )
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
            if heartbeat is not None and broker_answers(actors[METHOD_ISSUE.actor], logger):
                heartbeat.touch()
            publish = _cycle(actors, loop=loop, sweep_turn=next(sweep_turns))
            if not loop or _wait_publishing_mail(shutdown, interval, publish):
                break
    except KeyboardInterrupt:
        pass
    finally:
        broker.close()
