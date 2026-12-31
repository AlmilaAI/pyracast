import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import cache
from typing import Any, Literal
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models import Max, Q, QuerySet

from pyracast.incidents.capacity_timeline import in_force
from pyracast.incidents.evidence import (
    PRICE_CALL,
    IncidentEvidence,
    _newest_revisions,
    decode_effect,
    decode_grid_limit,
    decode_instant,
    decode_moment,
    decode_panels,
    decode_recorded,
    decode_stations,
    select_incidents_from_revisions,
)
from pyracast.incidents.models import (
    EQUIPMENT_EFFECTS,
    OPEN_LOSS_EFFECTS,
    IncidentKind,
    IncidentRevision,
    OpenLossAnswer,
    OutageCandidateKind,
    OutageEffect,
    OutageReviewStatus,
    PartialLossContradiction,
    PlantIncident,
    StopDecision,
)
from pyracast.incidents.stop_decisions import visible_candidates
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from pyracast.plants.stop_checks import on_seen_evidence
from pyracast.stored_data import decoding

type RecordedOutage = PlantIncident | IncidentEvidence

REST_DAYS = timedelta(days=7)
# A later end is no longer news to the plant, and its readings have long arrived.
END_WATCHED_FOR = timedelta(days=7)
# Stations or panels whose stated end passed before this day are not asked about any more: the
# question lasted two days then.
ENDS_ASKED_FROM = date(2026, 12, 25)
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class OpenLossQuestionKind(models.TextChoices):
    STILL_SO = "still_so", "Still so"
    RAN_OVER = "ran_over", "Ran over"
    REOPENED = "reopened", "Reopened by the meter"
    METER_CONTRADICTION = "meter_contradiction", "Meter contradicts outage"


@dataclass(frozen=True)
class ContradictionEvidence:
    starts_at: datetime
    ends_at: datetime
    peak_mw: float
    remaining_cap_mw: float
    recorded_stations_out_count: int | None = None


class StopQuestionKind(models.TextChoices):
    """Asked by mail about a proven stop that nobody has recorded."""

    STOPPED_YESTERDAY = "stopped_yesterday", "Stopped yesterday"
    STOPPED_EARLIER = "stopped_earlier", "Stopped before yesterday"


@dataclass(frozen=True)
class OpenLossQuestionState:
    kind: OpenLossQuestionKind | None
    next_ask_on: date | None
    latest_answer_id: int | None
    latest_answer_on: date | None = None
    # The stated end after which the meter went on showing a standstill.
    reopened_from: datetime | None = None
    # Of an ended job, the stations the forecast counts on again; its record may name more.
    stations_back: tuple[int, ...] = ()
    contradiction: ContradictionEvidence | None = None


def decode_optional_day(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("A stored calendar day is not text.")
    if not _ISO_DAY.match(value):
        raise ValueError("A stored calendar day must be an ISO YYYY-MM-DD date.")
    return date.fromisoformat(value)


def is_open_loss(row: PlantIncident) -> bool:
    return row.cancelled_at is None and row.ends_at is None and row.effect in OPEN_LOSS_EFFECTS


def plants_with_equipment_out(plant_ids: Collection[int], now: datetime) -> frozenset[int]:
    """Those whose record says at this moment that stations or panels are out."""
    return frozenset(
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=now),
            plant_id__in=plant_ids,
            effect__in=EQUIPMENT_EFFECTS,
            cancelled_at__isnull=True,
            starts_at__lte=now,
        ).values_list("plant_id", flat=True)
    )


def is_open_stop(row: PlantIncident) -> bool:
    return is_open_loss(row) and stops_plant(row)


def return_is_awaited(row: PlantIncident, now: datetime) -> bool:
    return (
        row.cancelled_at is None
        and row.effect in OPEN_LOSS_EFFECTS
        and (row.ends_at is None or row.ends_at > now)
    )


def meter_may_move(row: PlantIncident, now: datetime) -> bool:
    """Whether readings may end this full stop, or show that it outlasted its stated end."""
    if row.cancelled_at is not None or not stops_plant(row):
        return False
    return row.ends_at is None or (
        row.planned
        and not row.ended_from_production
        # A plant that stands for the price is as able to run after it as before.
        and row.kind != IncidentKind.PRICE
        and row.ends_at > now - END_WATCHED_FOR
    )


def stated_as_estimate(starts_at: datetime, recorded_at: datetime) -> bool:
    """The end of an outage reported after it began; a job entered ahead ends as planned."""
    return starts_at <= recorded_at


def stated_before_its_end(row: PlantIncident, suffix: Sequence[IncidentRevision]) -> bool:
    """`suffix` holds the revisions of the present loss, from the newest."""
    return row.ends_at is not None and _foretold(
        suffix, row.ends_at, planned=row.planned and stops_plant(row)
    )


def _stated_at(revision: IncidentRevision) -> datetime:
    """When the loss was stated: the proposal time for an approved request, else stored time."""
    with decoding("incident_revision", revision.pk):
        stated = decode_moment(decode_recorded(revision).get("stated_at"))
    return stated or revision.created_at


def _foretold(suffix: Sequence[IncidentRevision], ends_at: datetime, *, planned: bool) -> bool:
    """A report may be approved, and so stored, only after the end it foretold."""
    return _stated_at(suffix[-1]) < ends_at or (planned and suffix[-1].revision == 1)


def _yesterday(now: datetime, zone: ZoneInfo) -> datetime:
    return local_day_bounds(now.astimezone(zone).date() - timedelta(days=1), zone.key)[0]


def _asked_since(effect: str, now: datetime, zone: ZoneInfo) -> datetime:
    """An end is asked about on its last day and the next, so that a morning email carries it; one
    of stations or panels until somebody answers, since no meter shows that they are still out."""
    yesterday = _yesterday(now, zone)
    if effect not in EQUIPMENT_EFFECTS:
        return yesterday
    return min(yesterday, local_day_bounds(ENDS_ASKED_FROM, zone.key)[0])


def _mailed_today(ends_at: datetime, now: datetime, zone: ZoneInfo) -> bool:
    """Our rule: the email repeats an unanswered question every seventh day after the end."""
    passed = now.astimezone(zone).date() - ends_at.astimezone(zone).date()
    return ends_at > _yesterday(now, zone) or passed % REST_DAYS == timedelta()


def _unsettled(now: datetime, zones: Collection[ZoneInfo]) -> Q:
    """The losses that run and those whose passed end may still be asked about."""
    unsettled = Q(ends_at__isnull=True)
    for effect in OPEN_LOSS_EFFECTS:
        since = min(_asked_since(effect, now, zone) for zone in zones)
        unsettled |= Q(effect=effect, ends_at__gt=since)
    return unsettled


def _concerned(
    rows: Sequence[PlantIncident], now: datetime, zones: Mapping[int, ZoneInfo]
) -> dict[int, tuple[PlantIncident, frozenset[int]]]:
    """Of plants' begun outages, those that still run and those whose end is asked about, by id,
    each with the stations it gave back. Nobody is asked about a stop that the system entered."""
    rows = [row for row in rows if not row.automatic]
    ended: set[int] = set()
    first_end: dict[int, datetime] = {}
    for row in rows:
        if (
            row.cancelled_at is None
            and row.ends_at is not None
            and _asked_since(row.effect, now, zones[row.plant_id]) < row.ends_at <= now
            and (row.planned or not stops_plant(row))
        ):
            ended.add(row.pk)
            first_end[row.plant_id] = min(row.ends_at, first_end.get(row.plant_id, now))
    lately_by_plant: dict[int, list[PlantIncident]] = {}
    if ended:
        plant_filter = Q()
        for pk, end in first_end.items():
            plant_filter |= Q(plant_id=pk) & (Q(ends_at__isnull=True) | Q(ends_at__gt=end))
        for item in PlantIncident.objects.filter(
            plant_filter,
            cancelled_at__isnull=True,
            starts_at__lte=now,
        ):
            lately_by_plant.setdefault(item.plant_id, []).append(item)

    concerned: dict[int, tuple[PlantIncident, frozenset[int]]] = {}
    for row in rows:
        if return_is_awaited(row, now):
            concerned[row.pk] = row, frozenset()
        elif row.pk in ended and row.ends_at is not None:
            lately = lately_by_plant.get(row.plant_id, ())
            if stops_plant(row):
                if _may_still_stand(row.starts_at, row.ends_at, row.created_at, lately):
                    concerned[row.pk] = row, frozenset()
            elif row.effect == OutageEffect.GRID_LIMIT:
                concerned[row.pk] = row, frozenset()
            elif row.effect == OutageEffect.REDUCED_CAPACITY:
                if _panels_back(lately, row.ends_at):
                    concerned[row.pk] = row, frozenset()
            elif back := _stations_back(row.stations_out, lately, row.ends_at, now):
                concerned[row.pk] = row, back
    return concerned


def _may_still_stand(
    starts_at: datetime,
    ends_at: datetime,
    recorded_at: datetime,
    lately: Iterable[RecordedOutage],
) -> bool:
    """A later stop on record says more than the question would."""
    return stated_as_estimate(starts_at, recorded_at) and not any(
        stops_plant(row) and (row.ends_at is None or row.ends_at > ends_at) for row in lately
    )


def stops_plant(outage: RecordedOutage) -> bool:
    return outage.effect == OutageEffect.PLANT_STOPPED


def _panels_back(lately: Iterable[RecordedOutage], ended_at: datetime) -> bool:
    return not any(
        row.effect == OutageEffect.REDUCED_CAPACITY
        and (row.ends_at is None or row.ends_at > ended_at)
        for row in lately
    )


def _stations_back(
    stations: Iterable[int],
    lately: Iterable[RecordedOutage],
    ended_at: datetime,
    now: datetime,
) -> frozenset[int]:
    """Of stations whose outage ended, those the forecast counts on from then: no other record
    holds them or ended later, and the plant has not stood ever since."""

    def outages_at(moment: datetime) -> list[RecordedOutage]:
        return [row for row in lately if in_force((row.starts_at, row.ends_at), moment)]

    if all(any(map(stops_plant, outages_at(moment))) for moment in (ended_at, now)):
        return frozenset()
    superseded = (
        row.stations_out for row in lately if row.ends_at is None or row.ends_at > ended_at
    )
    return frozenset(stations).difference(*superseded)


def loss_state_key(snapshot: Mapping[str, Any]) -> tuple[object, ...]:
    effect = decode_effect(snapshot["effect"])
    return (
        effect,
        decode_instant(snapshot["starts_at"]),
        decode_moment(snapshot["ends_at"]),
        decode_moment(snapshot["cancelled_at"]),
        decode_stations(snapshot["stations_out"]),
        decode_grid_limit(snapshot.get("grid_limit_mw")),
        # Snapshots recorded before effects keep old figures that only reduced-capacity losses read.
        decode_panels(snapshot["available_dc_mw"])
        if effect == OutageEffect.REDUCED_CAPACITY
        else None,
    )


def unchanged_loss_state_revisions(
    revisions_desc: Sequence[IncidentRevision],
) -> tuple[IncidentRevision, ...]:
    """Newest contiguous revisions sharing the current recorded loss state."""
    if not revisions_desc:
        return ()
    with decoding("incident_revision", revisions_desc[0].pk):
        current_key = loss_state_key(decode_recorded(revisions_desc[0]))
    suffix = [revisions_desc[0]]
    for revision in revisions_desc[1:]:
        with decoding("incident_revision", revision.pk):
            if loss_state_key(decode_recorded(revision)) != current_key:
                break
        suffix.append(revision)
    return tuple(suffix)


def latest_answer(answers: Iterable[OpenLossAnswer]) -> OpenLossAnswer | None:
    return max(answers, key=lambda answer: (answer.answered_on, answer.pk), default=None)


def evaluate_open_loss_question(
    latest: OpenLossAnswer | None, today: date, other_ended_at: datetime | None = None
) -> OpenLossQuestionState:
    if latest is None:
        return OpenLossQuestionState(OpenLossQuestionKind.STILL_SO, None, None)
    resume_on = latest.answered_on + REST_DAYS
    # Once another loss has ended, an answer about the panels left by both is out of date.
    outdated = other_ended_at is not None and other_ended_at > latest.answered_at
    rests = today < resume_on and not outdated
    return OpenLossQuestionState(
        kind=None if rests else OpenLossQuestionKind.STILL_SO,
        next_ask_on=resume_on if rests else None,
        latest_answer_id=latest.pk,
        latest_answer_on=latest.answered_on,
    )


def _contradiction_entry(
    row: PartialLossContradiction,
) -> tuple[int, ContradictionEvidence]:
    return (
        row.revision_id,
        ContradictionEvidence(
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            peak_mw=row.peak_mw,
            remaining_cap_mw=row.remaining_cap_mw,
            recorded_stations_out_count=row.recorded_stations_out_count,
        ),
    )


def open_contradictions_by_incident(
    incident_ids: Sequence[int],
    *,
    known_at: datetime | None = None,
) -> dict[int, tuple[int, ContradictionEvidence]]:
    if not incident_ids:
        return {}
    rows = PartialLossContradiction.objects.filter(incident_id__in=incident_ids)
    if known_at is None:
        rows = rows.filter(resolved_at__isnull=True)
    else:
        rows = rows.filter(
            Q(resolved_at__isnull=True) | Q(resolved_at__gt=known_at),
            detected_at__lte=known_at,
        )
    return {
        row.incident_id: _contradiction_entry(row)
        for row in rows.order_by("incident_id", "detected_at", "pk")
    }


def open_contradictions_in(
    region_id: int, known_at: datetime
) -> dict[int, tuple[int, ContradictionEvidence]]:
    """Open meter contradictions of the region's plant known at `known_at`, in one lookup."""
    rows = PartialLossContradiction.objects.filter(
        Q(resolved_at__isnull=True) | Q(resolved_at__gt=known_at),
        plant__region_id=region_id,
        detected_at__lte=known_at,
    ).order_by("incident_id", "detected_at", "pk")
    return {row.incident_id: _contradiction_entry(row) for row in rows}


@dataclass(frozen=True)
class _History:
    """What was recorded and answered about a loss since it last changed, from the newest."""

    suffix: tuple[IncidentRevision, ...]
    answers: tuple[OpenLossAnswer, ...]
    # The end that the record had until the meter took it away.
    reopened_from: datetime | None


def _question_state(
    history: _History,
    *,
    ends_at: datetime | None,
    planned: bool,
    now: datetime,
    zone: ZoneInfo,
    contradiction: tuple[int, ContradictionEvidence] | None = None,
    other_ended_at: datetime | None = None,
) -> OpenLossQuestionState | None:
    """None for a loss whose end somebody has reported or confirmed."""
    today, suffix = now.astimezone(zone).date(), history.suffix
    if ends_at is None:
        state = evaluate_open_loss_question(latest_answer(history.answers), today, other_ended_at)
    elif history.answers or not _foretold(suffix, ends_at, planned=planned):
        return None
    else:
        has_come = ends_at <= now
        state = OpenLossQuestionState(
            OpenLossQuestionKind.RAN_OVER if has_come else None, None, None
        )
        if has_come:
            return state
    if contradiction is not None and any(rev.pk == contradiction[0] for rev in suffix):
        # Meter contradiction overrides the 7-day rest and same-day hold until resolved.
        return replace(
            state,
            kind=OpenLossQuestionKind.METER_CONTRADICTION,
            next_ask_on=None,
            contradiction=contradiction[1],
        )
    stated_on = suffix[-1].created_at.astimezone(zone).date()
    if (
        history.reopened_from is not None
        and today <= stated_on + timedelta(days=1)
        and all(answer.actor_id is None for answer in history.answers)
    ):
        return replace(
            state,
            kind=OpenLossQuestionKind.REOPENED,
            next_ask_on=None,
            reopened_from=history.reopened_from,
        )
    if state.kind is not None and stated_on == today:
        return replace(state, kind=None, next_ask_on=today + timedelta(days=1))
    return state


def _end_taken_by_meter(
    revisions_desc: Sequence[IncidentRevision], suffix: Sequence[IncidentRevision]
) -> datetime | None:
    if len(suffix) == len(revisions_desc) or suffix[0].actor_id is not None:
        return None
    earlier = revisions_desc[len(suffix)]
    with decoding("incident_revision", earlier.pk):
        return decode_moment(decode_recorded(earlier)["ends_at"])


def _load_histories(
    revisions_by_incident: Mapping[int, Sequence[IncidentRevision]],
    *,
    known_at: datetime | None = None,
) -> dict[int, _History]:
    suffixes = {
        incident_id: unchanged_loss_state_revisions(revisions_desc)
        for incident_id, revisions_desc in revisions_by_incident.items()
    }
    answers = OpenLossAnswer.objects.filter(
        revision_id__in=[revision.pk for suffix in suffixes.values() for revision in suffix]
    )
    if known_at is not None:
        answers = answers.filter(answered_at__lte=known_at)
    answers_by_revision: dict[int, list[OpenLossAnswer]] = {}
    for answer in answers.order_by("-answered_on", "-pk"):
        answers_by_revision.setdefault(answer.revision_id, []).append(answer)
    return {
        incident_id: _History(
            suffix,
            tuple(
                answer for revision in suffix for answer in answers_by_revision.get(revision.pk, ())
            ),
            _end_taken_by_meter(revisions_by_incident[incident_id], suffix),
        )
        for incident_id, suffix in suffixes.items()
    }


def _other_ends(rows: Iterable[PlantIncident], now: datetime) -> dict[int, datetime]:
    """By running record of panels, whose total counts in what else is out, when another loss of
    stations or panels last ended."""
    panels = {
        row.pk: row.plant_id
        for row in rows
        if row.effect == OutageEffect.REDUCED_CAPACITY and row.ends_at is None
    }
    if not panels:
        return {}
    ended = dict(
        PlantIncident.objects.filter(
            plant_id__in=panels.values(),
            effect__in=EQUIPMENT_EFFECTS,
            cancelled_at__isnull=True,
            ends_at__lte=now,
        )
        .order_by()
        .values_list("plant_id")
        .annotate(Max("ends_at"))
    )
    return {pk: ended[plant_id] for pk, plant_id in panels.items() if plant_id in ended}


def _history(row: PlantIncident) -> _History:
    revisions = IncidentRevision.objects.filter(incident=row, revision__lte=row.revision)
    return _load_histories({row.pk: list(revisions.order_by("-revision"))})[row.pk]


def current_open_loss_state(
    plant: Plant, row: PlantIncident, now: datetime
) -> tuple[IncidentRevision, OpenLossQuestionState] | None:
    zone = ZoneInfo(plant.region.timezone)
    concerned = _concerned([row], now, {plant.pk: zone}).get(row.pk)
    if concerned is None:
        return None
    history = _history(row)
    state = _question_state(
        history,
        ends_at=row.ends_at,
        planned=row.planned,
        now=now,
        zone=zone,
        contradiction=open_contradictions_by_incident([row.pk]).get(row.pk),
        other_ended_at=_other_ends([row], now).get(row.pk),
    )
    if state is None:
        return None
    return history.suffix[0], replace(state, stations_back=tuple(sorted(concerned[1])))


def latest_open_loss_answer_id(plant: Plant, incident_id: int) -> int | None:
    row = PlantIncident.objects.get(pk=incident_id, plant=plant)
    latest = latest_answer(_history(row).answers)
    return None if latest is None else latest.pk


def _open_loss_states(
    zones: Mapping[int, ZoneInfo], rows: Sequence[PlantIncident], now: datetime
) -> dict[int, OpenLossQuestionState]:
    concerned = _concerned([row for row in rows if row.starts_at <= now], now, zones)
    if not concerned:
        return {}
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in concerned}
    for revision in IncidentRevision.objects.filter(incident_id__in=concerned).order_by(
        "incident_id", "-revision"
    ):
        if revision.revision <= concerned[revision.incident_id][0].revision:
            by_incident[revision.incident_id].append(revision)
    contradictions = open_contradictions_by_incident(
        [pk for pk, (row, _) in concerned.items() if return_is_awaited(row, now)]
    )
    histories = _load_histories(by_incident)
    other_ends = _other_ends(
        (concerned[pk][0] for pk, told in histories.items() if told.answers), now
    )
    states: dict[int, OpenLossQuestionState] = {}
    for incident_id, history in histories.items():
        row, back = concerned[incident_id]
        state = _question_state(
            history,
            ends_at=row.ends_at,
            planned=row.planned,
            now=now,
            zone=zones[row.plant_id],
            contradiction=contradictions.get(incident_id),
            other_ended_at=other_ends.get(incident_id),
        )
        if state is not None:
            states[incident_id] = replace(state, stations_back=tuple(sorted(back)))
    return states


def open_loss_states_for_incidents(
    plant: Plant, rows: Sequence[PlantIncident], now: datetime
) -> dict[int, OpenLossQuestionState]:
    return _open_loss_states({plant.pk: ZoneInfo(plant.region.timezone)}, rows, now)


def ongoing_or_asked(
    plant: Plant, rows: QuerySet[PlantIncident], now: datetime
) -> tuple[list[PlantIncident], dict[int, OpenLossQuestionState]]:
    """The losses that run, and those whose end is asked about, with their questions."""
    zone = ZoneInfo(plant.region.timezone)
    losses = list(
        rows.filter(
            _unsettled(now, [zone]),
            cancelled_at__isnull=True,
            starts_at__lte=now,
            effect__in=OPEN_LOSS_EFFECTS,
        )
    )
    states = _open_loss_states({plant.pk: zone}, losses, now)
    return [row for row in losses if row.pk in states], states


@dataclass(frozen=True, slots=True)
class SiteQuestion:
    kind: Literal["candidate"] | OpenLossQuestionKind
    id: int
    effect: OutageEffect | None


def site_questions(
    plants: Sequence[Plant], now: datetime, *, administrator: bool
) -> dict[int, SiteQuestion]:
    candidates = (
        visible_candidates(now)
        .filter(
            plant_id__in=[plant.pk for plant in plants],
            kind=OutageCandidateKind.FULL_STOP,
            review_status=OutageReviewStatus.PENDING,
        )
        .order_by("plant_id", "-starts_at", "-pk")
        .distinct("plant_id")
        .values_list("plant_id", "pk")
    )
    questions = {plant_id: SiteQuestion("candidate", pk, None) for plant_id, pk in candidates}
    if not administrator:
        return questions
    remaining = {
        plant.pk: ZoneInfo(plant.region.timezone) for plant in plants if plant.pk not in questions
    }
    if not remaining:
        return questions
    rows = list(
        PlantIncident.objects.filter(
            _unsettled(now, remaining.values()),
            plant_id__in=remaining,
            cancelled_at__isnull=True,
            starts_at__lte=now,
            effect__in=OPEN_LOSS_EFFECTS,
        ).order_by("-starts_at", "-pk")
    )
    states = _open_loss_states(remaining, rows, now)
    for row in rows:
        state = states.get(row.pk)
        if row.plant_id not in questions and state and state.kind:
            questions[row.plant_id] = SiteQuestion(state.kind, row.pk, OutageEffect(row.effect))
    return questions


@dataclass(frozen=True)
class OpenLossPrompt:
    effect: OutageEffect
    since: date
    question: OpenLossQuestionKind | StopQuestionKind
    since_clock: str | None = None
    panels_mwp: float | None = None
    grid_limit_mw: float | None = None
    stations_out_count: int | None = None
    stations_out: tuple[int, ...] = ()
    # From when the forecast counts on what the outage held, or counted on it until the meter
    # showed that it went on.
    stated_end: datetime | None = None
    contradiction: ContradictionEvidence | None = None


def open_loss_prompts_known_at(
    plant_id: int,
    known_at: datetime,
    timezone: str,
    *,
    contradictions: Mapping[int, tuple[int, ContradictionEvidence]] | None = None,
) -> tuple[OpenLossPrompt, ...]:
    """What an email asks: nothing about a loss that a person stated the same plant day."""
    if known_at.utcoffset() is None:
        raise ValueError("An aware instant is required.")
    zone = ZoneInfo(timezone)
    return (
        *_recorded_loss_prompts(plant_id, known_at, zone, contradictions=contradictions),
        *_unrecorded_stop_prompts(plant_id, known_at, zone),
    )


def _unrecorded_stop_prompts(
    plant_id: int, known_at: datetime, zone: ZoneInfo
) -> tuple[OpenLossPrompt, ...]:
    """The open question about a plant that stood until yesterday's dusk."""
    yesterday = known_at.astimezone(zone).date() - timedelta(days=1)
    starts = StopDecision.objects.filter(
        on_seen_evidence("ends_at"),
        plant_id=plant_id,
        still_standing=True,
        withdrawn_at__isnull=True,
        decided_at__lte=known_at,
        candidate__review_status=OutageReviewStatus.PENDING,
        ends_at__gt=local_day_bounds(yesterday, zone.key)[0],
        ends_at__lte=local_day_bounds(yesterday, zone.key)[1],
    ).values_list("starts_at", flat=True)
    return tuple(
        OpenLossPrompt(
            effect=OutageEffect.PLANT_STOPPED,
            since=start.date(),
            question=StopQuestionKind.STOPPED_YESTERDAY
            if start.date() == yesterday
            else StopQuestionKind.STOPPED_EARLIER,
            since_clock=start.strftime("%H:%M"),
        )
        for start in (value.astimezone(zone) for value in starts)
    )


@dataclass(frozen=True)
class _StatedLoss:
    incident_id: int
    effect: OutageEffect
    starts_at: datetime
    ends_at: datetime | None
    planned: bool
    recorded_at: datetime
    stations_out: tuple[int, ...]
    panels_mwp: float | None
    grid_limit_mw: float | None


def _stated_loss(revision: IncidentRevision) -> _StatedLoss | None:
    """None for a record that no question can concern."""
    with decoding("incident_revision", revision.pk):
        data = decode_recorded(revision)
        effect = decode_effect(data["effect"])
        if (
            decode_moment(data["cancelled_at"]) is not None
            or effect not in OPEN_LOSS_EFFECTS
            or PRICE_CALL in data
        ):
            return None
        stations: tuple[int, ...] = ()
        panels_mwp: float | None = None
        if effect == OutageEffect.STATIONS_OUT:
            stations = decode_stations(data["stations_out"])
            if not stations:
                raise ValueError("A station outage has no stations out.")
        elif effect == OutageEffect.REDUCED_CAPACITY:
            panels = decode_panels(data["available_dc_mw"])
            if panels is None:
                raise ValueError("A panel capacity loss has no available panel capacity.")
            panels_mwp = float(panels)
        return _StatedLoss(
            incident_id=revision.incident_id,
            effect=effect,
            starts_at=decode_instant(data["starts_at"]),
            ends_at=decode_moment(data["ends_at"]),
            planned=bool(data.get("planned", False)),
            recorded_at=revision.incident.created_at,
            stations_out=stations,
            panels_mwp=panels_mwp,
            grid_limit_mw=decode_grid_limit(data.get("grid_limit_mw")),
        )


def _recorded_loss_prompts(
    plant_id: int,
    known_at: datetime,
    zone: ZoneInfo,
    *,
    contradictions: Mapping[int, tuple[int, ContradictionEvidence]] | None = None,
) -> tuple[OpenLossPrompt, ...]:
    revisions = _newest_revisions(plant_id, known_at).select_related("incident")

    @cache
    def lately() -> tuple[IncidentEvidence, ...]:
        newest = {revision.incident_id: (revision,) for revision in revisions}
        since = min(_asked_since(effect, known_at, zone) for effect in OPEN_LOSS_EFFECTS)
        until = known_at + timedelta.resolution
        return select_incidents_from_revisions(newest, since, until, known_at)

    def concerns(loss: _StatedLoss) -> bool:
        if loss.starts_at > known_at:
            return False
        if loss.ends_at is None or loss.ends_at > known_at:
            return True
        if loss.ends_at <= _asked_since(loss.effect, known_at, zone):
            return False
        if not _mailed_today(loss.ends_at, known_at, zone):
            return False
        if loss.effect == OutageEffect.REDUCED_CAPACITY:
            return _panels_back(lately(), loss.ends_at)
        return loss.effect != OutageEffect.PLANT_STOPPED or (
            loss.planned
            and _may_still_stand(loss.starts_at, loss.ends_at, loss.recorded_at, lately())
        )

    stated = [loss for revision in revisions if (loss := _stated_loss(revision)) is not None]
    losses = sorted(filter(concerns, stated), key=lambda loss: (loss.starts_at, loss.incident_id))
    if not losses:
        return ()
    other_ended_at = max(
        (
            loss.ends_at
            for loss in stated
            if loss.effect in EQUIPMENT_EFFECTS and loss.ends_at and loss.ends_at <= known_at
        ),
        default=None,
    )
    by_incident: dict[int, list[IncidentRevision]] = {loss.incident_id: [] for loss in losses}
    for revision in IncidentRevision.objects.filter(
        incident_id__in=by_incident, created_at__lte=known_at
    ).order_by("incident_id", "-revision"):
        by_incident[revision.incident_id].append(revision)
    histories = _load_histories(by_incident, known_at=known_at)
    if contradictions is None:
        running = [
            loss.incident_id for loss in losses if loss.ends_at is None or loss.ends_at > known_at
        ]
        contradictions = open_contradictions_by_incident(running, known_at=known_at)
    prompts: list[OpenLossPrompt] = []
    told_back: frozenset[int] = frozenset()
    for loss in losses:
        state = _question_state(
            histories[loss.incident_id],
            ends_at=loss.ends_at,
            planned=loss.planned,
            now=known_at,
            zone=zone,
            contradiction=contradictions.get(loss.incident_id),
            other_ended_at=(
                other_ended_at if loss.effect == OutageEffect.REDUCED_CAPACITY else None
            ),
        )
        if state is None or state.kind is None:
            continue
        stations = frozenset(loss.stations_out)
        if stations and state.kind == OpenLossQuestionKind.RAN_OVER and loss.ends_at is not None:
            stations = _stations_back(stations, lately(), loss.ends_at, known_at) - told_back
            if not stations:
                continue
            told_back |= stations
        started = loss.starts_at.astimezone(zone)
        prompts.append(
            OpenLossPrompt(
                effect=loss.effect,
                since=started.date(),
                question=state.kind,
                since_clock=(
                    started.strftime("%H:%M")
                    if loss.effect == OutageEffect.PLANT_STOPPED or started.time() != time.min
                    else None
                ),
                panels_mwp=loss.panels_mwp,
                grid_limit_mw=loss.grid_limit_mw,
                stations_out_count=len(stations) or None,
                stations_out=tuple(sorted(stations)),
                stated_end=state.reopened_from
                or (loss.ends_at if state.kind == OpenLossQuestionKind.RAN_OVER else None),
                contradiction=state.contradiction,
            )
        )
    return tuple(prompts)
