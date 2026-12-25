import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cache
from typing import Any
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.incidents.capacity_timeline import in_force
from pyracast.incidents.evidence import (
    IncidentEvidence,
    _newest_revisions,
    decode_effect,
    decode_instant,
    decode_moment,
    decode_panels,
    decode_recorded,
    decode_stations,
    select_incidents_from_revisions,
)
from pyracast.incidents.models import (
    OPEN_LOSS_EFFECTS,
    IncidentRevision,
    OpenLossAnswer,
    OutageCandidate,
    OutageCandidateKind,
    OutageEffect,
    OutageReviewStatus,
    PlantIncident,
    StopDecision,
)
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from pyracast.plants.production import plant_today
from pyracast.plants.stop_checks import on_seen_evidence
from pyracast.regions.models import Region
from pyracast.stored_data import decoding

type RecordedOutage = PlantIncident | IncidentEvidence

REST_DAYS = timedelta(days=7)
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class OpenLossQuestionKind(models.TextChoices):
    STILL_SO = "still_so", "Still so"
    EXPECTED_RETURN = "expected_return", "Expected return"
    RAN_OVER = "ran_over", "Ran over"


class StopQuestionKind(models.TextChoices):
    """Asked by mail about a proven stop that nobody has recorded."""

    STOPPED_YESTERDAY = "stopped_yesterday", "Stopped yesterday"
    STOPPED_EARLIER = "stopped_earlier", "Stopped before yesterday"


@dataclass(frozen=True)
class OpenLossQuestionState:
    kind: OpenLossQuestionKind | None
    next_ask_on: date | None
    latest_answer_id: int | None
    expected_return_on: date | None = None
    latest_answer_on: date | None = None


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


def _asked_about(
    rows: Sequence[PlantIncident], now: datetime, zone: ZoneInfo
) -> list[PlantIncident]:
    """Of one plant's outages, the open ones and those that gave something back at midnight."""
    midnight = local_day_bounds(now.astimezone(zone).date(), zone.key)[0]
    ended = {
        row.pk
        for row in rows
        if row.cancelled_at is None
        and row.ends_at == midnight
        and (row.planned if _stops_plant(row) else row.stations_out)
    }
    since_midnight = (
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=midnight),
            plant_id=rows[0].plant_id,
            cancelled_at__isnull=True,
            starts_at__lte=now,
        )
        if ended
        else ()
    )

    def is_back(row: PlantIncident) -> bool:
        if _stops_plant(row):
            return _may_still_stand(row.starts_at, row.created_at, since_midnight)
        return bool(_stations_back(row.stations_out, since_midnight, midnight, now))

    return [row for row in rows if is_open_loss(row) or (row.pk in ended and is_back(row))]


def _may_still_stand(
    starts_at: datetime, recorded_at: datetime, since_midnight: Iterable[RecordedOutage]
) -> bool:
    """A stop reported after it began; a job planned ahead ends as planned, and a later stop on
    record says more than the question would."""
    return starts_at <= recorded_at and not any(map(_stops_plant, since_midnight))


def _stops_plant(outage: RecordedOutage) -> bool:
    return outage.effect == OutageEffect.PLANT_STOPPED


def _stations_back(
    stations: Iterable[int],
    since_midnight: Iterable[RecordedOutage],
    midnight: datetime,
    now: datetime,
) -> frozenset[int]:
    """Of stations whose outage ended at midnight, those the forecast counts on from then: no
    other record holds them, and the plant has not stood ever since."""

    def outages_at(moment: datetime) -> list[RecordedOutage]:
        return [row for row in since_midnight if in_force((row.starts_at, row.ends_at), moment)]

    if all(any(map(_stops_plant, outages_at(moment))) for moment in (midnight, now)):
        return frozenset()
    return frozenset(stations).difference(*(row.stations_out for row in outages_at(midnight)))


def _may_run_over(
    suffix: Sequence[IncidentRevision], ends_at: datetime, zone: ZoneInfo, effect: str
) -> bool:
    """Stated before the last day began, an end is a plan and says nothing of how it went. The end
    of a full stop is a plan until it comes, also in a report approved later."""
    if effect == OutageEffect.PLANT_STOPPED:
        return suffix[-1].created_at < ends_at or suffix[-1].revision == 1
    stated_on = suffix[-1].created_at.astimezone(zone).date()
    return ends_at > local_day_bounds(stated_on, zone.key)[1]


def is_open_stop(row: PlantIncident) -> bool:
    return is_open_loss(row) and row.effect == OutageEffect.PLANT_STOPPED


def loss_state_key(snapshot: Mapping[str, Any]) -> tuple[object, ...]:
    effect = decode_effect(snapshot["effect"])
    return (
        effect,
        decode_instant(snapshot["starts_at"]),
        decode_moment(snapshot["ends_at"]),
        decode_moment(snapshot["cancelled_at"]),
        decode_stations(snapshot["stations_out"]),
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


def effective_latest_answer(
    suffix_answers: Sequence[OpenLossAnswer],
    *,
    current_revision_id: int | None = None,
    expected_return_on: date | None = None,
) -> OpenLossAnswer | None:
    eligible = (
        answer
        for answer in suffix_answers
        if current_revision_id is None
        or answer.revision_id == current_revision_id
        or expected_return_on is None
        or expected_return_on > answer.answered_on
    )
    return max(eligible, key=lambda answer: (answer.answered_on, answer.pk), default=None)


def _return_day_stated_on(
    suffix: Sequence[IncidentRevision], expected_return_on: date | None, zone: ZoneInfo
) -> date | None:
    """When a person gave the day this recorded loss carries; an edit that only kept it is no
    word on the loss."""
    if expected_return_on is None:
        return None
    stated_on = None
    for revision in suffix:
        with decoding("incident_revision", revision.pk):
            stated = decode_optional_day(decode_recorded(revision).get("expected_return_on"))
        if stated != expected_return_on:
            break
        stated_on = revision.created_at.astimezone(zone).date()
    return stated_on


def evaluate_open_loss_question(
    *,
    expected_return_on: date | None = None,
    expected_return_stated_on: date | None = None,
    latest_answer_on: date | None,
    latest_answer_id: int | None,
    today: date,
) -> OpenLossQuestionState:
    awaited = (
        expected_return_on
        if expected_return_on is not None
        and (latest_answer_on is None or latest_answer_on < expected_return_on)
        else None
    )

    def state(
        kind: OpenLossQuestionKind | None, *, next_ask_on: date | None = None
    ) -> OpenLossQuestionState:
        return OpenLossQuestionState(
            kind=kind,
            next_ask_on=next_ask_on,
            latest_answer_id=latest_answer_id,
            expected_return_on=awaited,
            latest_answer_on=latest_answer_on,
        )

    if awaited is not None and today >= awaited:
        return state(OpenLossQuestionKind.EXPECTED_RETURN)
    told_on = max(
        (day for day in (latest_answer_on, expected_return_stated_on) if day), default=None
    )
    if told_on is None:
        return state(OpenLossQuestionKind.STILL_SO)
    resume_on = min(told_on + REST_DAYS, awaited or date.max)
    if today < resume_on:
        return state(None, next_ask_on=resume_on)
    return state(OpenLossQuestionKind.STILL_SO)


def _question_state(
    suffix: Sequence[IncidentRevision],
    suffix_answers: Sequence[OpenLossAnswer],
    expected_return_on: date | None,
    *,
    effect: str,
    ends_at: datetime | None,
    today: date,
    zone: ZoneInfo,
) -> OpenLossQuestionState | None:
    """None for a loss whose end a person reported."""
    if ends_at is not None:
        if not _may_run_over(suffix, ends_at, zone, effect):
            return None
        return OpenLossQuestionState(
            kind=OpenLossQuestionKind.RAN_OVER, next_ask_on=None, latest_answer_id=None
        )
    latest = effective_latest_answer(
        suffix_answers, current_revision_id=suffix[0].pk, expected_return_on=expected_return_on
    )
    return evaluate_open_loss_question(
        expected_return_on=expected_return_on,
        expected_return_stated_on=_return_day_stated_on(suffix, expected_return_on, zone),
        latest_answer_on=None if latest is None else latest.answered_on,
        latest_answer_id=None if latest is None else latest.pk,
        today=today,
    )


def _load_suffix_answers(
    revisions_by_incident: Mapping[int, Sequence[IncidentRevision]],
    *,
    known_at: datetime | None = None,
) -> tuple[dict[int, tuple[IncidentRevision, ...]], dict[int, list[OpenLossAnswer]]]:
    """An ended record has no answers, so that the email about it does not depend on them."""
    suffix_by_incident: dict[int, tuple[IncidentRevision, ...]] = {}
    suffix_revision_ids: list[int] = []
    for incident_id, revisions_desc in revisions_by_incident.items():
        suffix = unchanged_loss_state_revisions(revisions_desc)
        suffix_by_incident[incident_id] = suffix
        with decoding("incident_revision", suffix[0].pk):
            ended = decode_moment(decode_recorded(suffix[0])["ends_at"]) is not None
        if not ended:
            suffix_revision_ids.extend(revision.pk for revision in suffix)
    answers_qs = OpenLossAnswer.objects.filter(revision_id__in=suffix_revision_ids)
    if known_at is not None:
        answers_qs = answers_qs.filter(answered_at__lte=known_at)
    answers_by_revision: dict[int, list[OpenLossAnswer]] = {}
    for answer in answers_qs.order_by("-answered_on", "-pk"):
        answers_by_revision.setdefault(answer.revision_id, []).append(answer)
    return suffix_by_incident, {
        incident_id: [
            answer for revision in suffix for answer in answers_by_revision.get(revision.pk, ())
        ]
        for incident_id, suffix in suffix_by_incident.items()
    }


def current_open_loss_state(
    plant: Plant, row: PlantIncident, now: datetime
) -> tuple[IncidentRevision, OpenLossQuestionState] | None:
    today, zone = plant_today(plant, now), ZoneInfo(plant.region.timezone)
    if not _asked_about([row], now, zone):
        return None
    revisions_desc = list(
        IncidentRevision.objects.filter(incident=row, revision__lte=row.revision).order_by(
            "-revision"
        )
    )
    suffix_by_incident, answers_by_incident = _load_suffix_answers({row.pk: revisions_desc})
    suffix = suffix_by_incident[row.pk]
    state = _question_state(
        suffix,
        answers_by_incident[row.pk],
        row.expected_return_on,
        effect=row.effect,
        ends_at=row.ends_at,
        today=today,
        zone=zone,
    )
    return None if state is None else (suffix[0], state)


def latest_open_loss_answer_id(plant: Plant, incident_id: int) -> int | None:
    row = PlantIncident.objects.filter(pk=incident_id, plant=plant).first()
    if row is None or not is_open_loss(row):
        return None
    revisions_desc = list(
        IncidentRevision.objects.filter(incident=row, revision__lte=row.revision).order_by(
            "-revision"
        )
    )
    suffix_by_incident, answers_by_incident = _load_suffix_answers({row.pk: revisions_desc})
    suffix = suffix_by_incident[row.pk]
    latest = effective_latest_answer(
        answers_by_incident[row.pk],
        current_revision_id=suffix[0].pk,
        expected_return_on=row.expected_return_on,
    )
    return None if latest is None else latest.pk


def open_loss_states_for_incidents(
    plant: Plant, rows: Sequence[PlantIncident], now: datetime
) -> dict[int, OpenLossQuestionState]:
    today = plant_today(plant, now)
    zone = ZoneInfo(plant.region.timezone)
    begun = [row for row in rows if row.starts_at <= now]
    row_by_incident = {row.pk: row for row in _asked_about(begun, now, zone)}
    if not row_by_incident:
        return {}
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in row_by_incident}
    for revision in IncidentRevision.objects.filter(incident_id__in=row_by_incident).order_by(
        "incident_id", "-revision"
    ):
        if revision.revision <= row_by_incident[revision.incident_id].revision:
            by_incident[revision.incident_id].append(revision)
    suffix_by_incident, answers_by_incident = _load_suffix_answers(by_incident)
    states = {
        incident_id: _question_state(
            suffix_by_incident[incident_id],
            suffix_answers,
            row_by_incident[incident_id].expected_return_on,
            effect=row_by_incident[incident_id].effect,
            ends_at=row_by_incident[incident_id].ends_at,
            today=today,
            zone=zone,
        )
        for incident_id, suffix_answers in answers_by_incident.items()
    }
    return {incident_id: state for incident_id, state in states.items() if state is not None}


def with_open_question_flags(
    plants: QuerySet[Plant], regions: Sequence[Region], now: datetime
) -> QuerySet[Plant]:
    """Annotate plants with cheap existence checks for pending candidates and open/ended losses."""
    midnights = {
        local_day_bounds(now.astimezone(ZoneInfo(tz)).date(), tz)[0]
        for tz in {region.timezone for region in regions}
    }
    loss_period = (
        Q(ends_at__isnull=True) | Q(ends_at__in=midnights) if midnights else Q(ends_at__isnull=True)
    )
    return plants.annotate(
        _has_pending_candidate=Exists(
            OutageCandidate.objects.filter(
                plant_id=OuterRef("pk"),
                retired_at__isnull=True,
                review_status=OutageReviewStatus.PENDING,
            ).filter(~Q(kind=OutageCandidateKind.FULL_STOP) | on_seen_evidence("observed_through"))
        ),
        _has_open_loss_row=Exists(
            PlantIncident.objects.filter(
                loss_period,
                plant_id=OuterRef("pk"),
                cancelled_at__isnull=True,
                starts_at__lte=now,
                effect__in=OPEN_LOSS_EFFECTS,
            )
        ),
    )


def plants_with_open_question(plants: Sequence[Plant], now: datetime) -> frozenset[int]:
    """Plant ids that have a pending outage candidate or an unanswered open-loss question."""
    flagged = {plant.pk for plant in plants if getattr(plant, "_has_pending_candidate", False)}
    to_check = {
        plant.pk: plant
        for plant in plants
        if plant.pk not in flagged and getattr(plant, "_has_open_loss_row", False)
    }
    if not to_check:
        return frozenset(flagged)
    zones = {pk: ZoneInfo(plant.region.timezone) for pk, plant in to_check.items()}
    midnights = {
        pk: local_day_bounds(now.astimezone(zone).date(), zone.key)[0] for pk, zone in zones.items()
    }
    rows = list(
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__in=set(midnights.values())),
            plant_id__in=to_check,
            cancelled_at__isnull=True,
            starts_at__lte=now,
            effect__in=OPEN_LOSS_EFFECTS,
        )
    )
    ended_rows = [
        row
        for row in rows
        if row.ends_at == midnights[row.plant_id]
        and (row.planned if _stops_plant(row) else bool(row.stations_out))
    ]
    since_by_plant: dict[int, list[PlantIncident]] = {}
    if ended_rows:
        ended_plants = {row.plant_id for row in ended_rows}
        plant_filter = Q()
        for pk in ended_plants:
            plant_filter |= Q(plant_id=pk) & (
                Q(ends_at__isnull=True) | Q(ends_at__gt=midnights[pk])
            )
        for item in PlantIncident.objects.filter(
            plant_filter,
            cancelled_at__isnull=True,
            starts_at__lte=now,
        ):
            since_by_plant.setdefault(item.plant_id, []).append(item)
    ended_ids = {row.pk for row in ended_rows}

    def is_back(row: PlantIncident) -> bool:
        since_midnight = since_by_plant.get(row.plant_id, ())
        if _stops_plant(row):
            return _may_still_stand(row.starts_at, row.created_at, since_midnight)
        return bool(_stations_back(row.stations_out, since_midnight, midnights[row.plant_id], now))

    row_by_incident = {
        row.pk: row for row in rows if is_open_loss(row) or (row.pk in ended_ids and is_back(row))
    }
    if not row_by_incident:
        return frozenset(flagged)
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in row_by_incident}
    for revision in IncidentRevision.objects.filter(incident_id__in=row_by_incident).order_by(
        "incident_id", "-revision"
    ):
        by_incident[revision.incident_id].append(revision)
    suffix_by_incident, answers_by_incident = _load_suffix_answers(by_incident)
    for incident_id, suffix_answers in answers_by_incident.items():
        row = row_by_incident[incident_id]
        zone = zones[row.plant_id]
        state = _question_state(
            suffix_by_incident[incident_id],
            suffix_answers,
            row.expected_return_on,
            effect=row.effect,
            ends_at=row.ends_at,
            today=now.astimezone(zone).date(),
            zone=zone,
        )
        if state is not None and state.kind is not None:
            flagged.add(row.plant_id)
    return frozenset(flagged)


@dataclass(frozen=True)
class OpenLossPrompt:
    effect: OutageEffect
    since: date
    question: OpenLossQuestionKind | StopQuestionKind
    since_clock: str | None = None
    panels_mwp: float | None = None
    stations_out_count: int | None = None
    stations_out: tuple[int, ...] = ()
    expected_return_on: date | None = None


def open_loss_prompts_known_at(
    plant_id: int, known_at: datetime, timezone: str
) -> tuple[OpenLossPrompt, ...]:
    """What an email asks: nothing about a loss that a person stated the same plant day."""
    if known_at.utcoffset() is None:
        raise ValueError("An aware instant is required.")
    zone = ZoneInfo(timezone)
    return (
        *_recorded_loss_prompts(plant_id, known_at, zone),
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


def _recorded_loss_prompts(
    plant_id: int, known_at: datetime, zone: ZoneInfo
) -> tuple[OpenLossPrompt, ...]:
    today = known_at.astimezone(zone).date()
    midnight = local_day_bounds(today, zone.key)[0]
    revisions = _newest_revisions(plant_id, known_at).select_related("incident")

    @cache
    def since_midnight() -> tuple[IncidentEvidence, ...]:
        newest = {revision.incident_id: (revision,) for revision in revisions}
        until = known_at + timedelta.resolution
        return select_incidents_from_revisions(newest, midnight, until, known_at)

    active: list[
        tuple[
            datetime,
            int,
            OutageEffect,
            tuple[int, ...],
            float | None,
            date | None,
            datetime | None,
        ]
    ] = []
    for revision in revisions:
        with decoding("incident_revision", revision.pk):
            data = decode_recorded(revision)
            if decode_moment(data["cancelled_at"]) is not None:
                continue
            ends_at = decode_moment(data["ends_at"])
            if ends_at is not None and ends_at != midnight:
                continue
            effect = decode_effect(data["effect"])
            starts_at = decode_instant(data["starts_at"])
            if effect not in OPEN_LOSS_EFFECTS or starts_at > known_at:
                continue
            if (
                ends_at is not None
                and effect == OutageEffect.PLANT_STOPPED
                and not (
                    data.get("planned", False)
                    and _may_still_stand(starts_at, revision.incident.created_at, since_midnight())
                )
            ):
                continue
            expected_return_on = decode_optional_day(data.get("expected_return_on"))
            stations_out: tuple[int, ...] = ()
            panels_mwp: float | None = None
            if effect == OutageEffect.STATIONS_OUT:
                stations_out = decode_stations(data["stations_out"])
                if not stations_out:
                    raise ValueError("A station outage has no stations out.")
            elif effect == OutageEffect.REDUCED_CAPACITY:
                panels = decode_panels(data["available_dc_mw"])
                if panels is None:
                    raise ValueError("A panel capacity loss has no available panel capacity.")
                panels_mwp = float(panels)
            active.append(
                (
                    starts_at,
                    revision.incident_id,
                    effect,
                    stations_out,
                    panels_mwp,
                    expected_return_on,
                    ends_at,
                )
            )
    if not active:
        return ()
    active.sort(key=lambda item: (item[0], item[1]))
    incident_ids = [item[1] for item in active]
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in incident_ids}
    for revision in IncidentRevision.objects.filter(
        incident_id__in=incident_ids, created_at__lte=known_at
    ).order_by("incident_id", "-revision"):
        by_incident[revision.incident_id].append(revision)
    suffix_by_incident, answers_by_incident = _load_suffix_answers(by_incident, known_at=known_at)
    prompts: list[OpenLossPrompt] = []
    told_back: frozenset[int] = frozenset()
    for (
        starts_at,
        incident_id,
        effect,
        stations,
        panels_mwp,
        expected_return_on,
        ends_at,
    ) in active:
        suffix = suffix_by_incident[incident_id]
        if ends_at is None and suffix[-1].created_at.astimezone(zone).date() == today:
            continue
        state = _question_state(
            suffix,
            answers_by_incident[incident_id],
            expected_return_on,
            effect=effect,
            ends_at=ends_at,
            today=today,
            zone=zone,
        )
        if state is not None and state.kind is not None:
            asked_stations = frozenset(stations)
            if stations and ends_at is not None:
                back = _stations_back(stations, since_midnight(), midnight, known_at)
                asked_stations = back - told_back
                if not asked_stations:
                    continue
                told_back |= asked_stations
            prompts.append(
                OpenLossPrompt(
                    effect=effect,
                    since=starts_at.astimezone(zone).date(),
                    question=state.kind,
                    since_clock=(
                        starts_at.astimezone(zone).strftime("%H:%M")
                        if effect == OutageEffect.PLANT_STOPPED
                        else None
                    ),
                    panels_mwp=panels_mwp,
                    stations_out_count=len(asked_stations) or None,
                    stations_out=tuple(sorted(asked_stations)),
                    expected_return_on=(
                        state.expected_return_on
                        if state.kind == OpenLossQuestionKind.EXPECTED_RETURN
                        else None
                    ),
                )
            )
    return tuple(prompts)
