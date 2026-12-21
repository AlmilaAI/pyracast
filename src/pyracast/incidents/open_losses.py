from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db import models

from pyracast.forecasts.faults import decoding
from pyracast.incidents.evidence import (
    _newest_revisions,
    decode_effect,
    decode_instant,
    decode_moment,
    decode_panels,
    decode_recorded,
    decode_stations,
)
from pyracast.incidents.models import (
    PARTIAL_EFFECTS,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PlantIncident,
)
from pyracast.plants.models import Plant
from pyracast.plants.production import plant_today

REST_DAYS = timedelta(days=7)


class OpenLossQuestionKind(models.TextChoices):
    STILL_SO = "still_so", "Still so"


@dataclass(frozen=True)
class OpenLossQuestionState:
    kind: OpenLossQuestionKind | None
    next_ask_on: date | None
    latest_answer_id: int | None


def is_open_partial(row: PlantIncident) -> bool:
    return row.cancelled_at is None and row.ends_at is None and row.effect in PARTIAL_EFFECTS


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


def effective_latest_answer(suffix_answers: Sequence[OpenLossAnswer]) -> OpenLossAnswer | None:
    return max(suffix_answers, key=lambda answer: (answer.answered_on, answer.pk), default=None)


def evaluate_open_loss_question(
    *,
    latest_answer_on: date | None,
    latest_answer_id: int | None,
    today: date,
) -> OpenLossQuestionState:
    if latest_answer_on is None:
        return OpenLossQuestionState(
            kind=OpenLossQuestionKind.STILL_SO,
            next_ask_on=None,
            latest_answer_id=None,
        )
    resume_on = latest_answer_on + REST_DAYS
    if today < resume_on:
        return OpenLossQuestionState(
            kind=None,
            next_ask_on=resume_on,
            latest_answer_id=latest_answer_id,
        )
    return OpenLossQuestionState(
        kind=OpenLossQuestionKind.STILL_SO,
        next_ask_on=None,
        latest_answer_id=latest_answer_id,
    )


def current_open_loss_state(
    plant: Plant, row: PlantIncident, now: datetime
) -> tuple[IncidentRevision, OpenLossQuestionState]:
    revisions_desc = list(
        IncidentRevision.objects.filter(incident=row, revision__lte=row.revision).order_by(
            "-revision"
        )
    )
    suffix = unchanged_loss_state_revisions(revisions_desc)
    answers = list(
        OpenLossAnswer.objects.filter(revision_id__in=[rev.pk for rev in suffix]).order_by(
            "-answered_on", "-pk"
        )
    )
    latest = effective_latest_answer(answers)
    state = evaluate_open_loss_question(
        latest_answer_on=None if latest is None else latest.answered_on,
        latest_answer_id=None if latest is None else latest.pk,
        today=plant_today(plant, now),
    )
    return suffix[0], state


def open_loss_states_for_incidents(
    plant: Plant, rows: Sequence[PlantIncident], now: datetime
) -> dict[int, OpenLossQuestionState]:
    revision_by_incident = {row.pk: row.revision for row in rows if is_open_partial(row)}
    if not revision_by_incident:
        return {}
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in revision_by_incident}
    for revision in IncidentRevision.objects.filter(incident_id__in=revision_by_incident).order_by(
        "incident_id", "-revision"
    ):
        if revision.revision <= revision_by_incident[revision.incident_id]:
            by_incident[revision.incident_id].append(revision)
    suffix_by_incident: dict[int, tuple[IncidentRevision, ...]] = {}
    suffix_revision_ids: list[int] = []
    for incident_id, revisions_desc in by_incident.items():
        suffix = unchanged_loss_state_revisions(revisions_desc)
        suffix_by_incident[incident_id] = suffix
        suffix_revision_ids.extend(revision.pk for revision in suffix)
    answers_by_revision: dict[int, list[OpenLossAnswer]] = {}
    for answer in OpenLossAnswer.objects.filter(revision_id__in=suffix_revision_ids).order_by(
        "-answered_on", "-pk"
    ):
        answers_by_revision.setdefault(answer.revision_id, []).append(answer)
    today = plant_today(plant, now)
    states: dict[int, OpenLossQuestionState] = {}
    for incident_id, suffix in suffix_by_incident.items():
        suffix_answers = [
            answer for revision in suffix for answer in answers_by_revision.get(revision.pk, ())
        ]
        latest = effective_latest_answer(suffix_answers)
        states[incident_id] = evaluate_open_loss_question(
            latest_answer_on=None if latest is None else latest.answered_on,
            latest_answer_id=None if latest is None else latest.pk,
            today=today,
        )
    return states


@dataclass(frozen=True)
class OpenLossPrompt:
    effect: OutageEffect
    since: date
    question: OpenLossQuestionKind
    panels_mwp: float | None = None
    stations_out_count: int | None = None


def open_loss_prompts_known_at(
    plant_id: int, known_at: datetime, timezone: str
) -> tuple[OpenLossPrompt, ...]:
    if known_at.utcoffset() is None:
        raise ValueError("An aware instant is required.")
    zone = ZoneInfo(timezone)
    active: list[tuple[datetime, int, OutageEffect, int | None, float | None]] = []
    for revision in _newest_revisions(plant_id, known_at):
        with decoding("incident_revision", revision.pk):
            data = decode_recorded(revision)
            if (
                decode_moment(data["cancelled_at"]) is not None
                or decode_moment(data["ends_at"]) is not None
            ):
                continue
            effect = decode_effect(data["effect"])
            if effect not in PARTIAL_EFFECTS:
                continue
            starts_at = decode_instant(data["starts_at"])
            if effect == OutageEffect.STATIONS_OUT:
                stations_out = decode_stations(data["stations_out"])
                if not stations_out:
                    raise ValueError("A station outage has no stations out.")
                stations_count: int | None = len(stations_out)
                panels_mwp: float | None = None
            else:
                panels = decode_panels(data["available_dc_mw"])
                if panels is None:
                    raise ValueError("A panel capacity loss has no available panel capacity.")
                stations_count = None
                panels_mwp = float(panels)
            active.append((starts_at, revision.incident_id, effect, stations_count, panels_mwp))
    if not active:
        return ()
    active.sort(key=lambda item: (item[0], item[1]))
    incident_ids = [item[1] for item in active]
    by_incident: dict[int, list[IncidentRevision]] = {pk: [] for pk in incident_ids}
    for revision in IncidentRevision.objects.filter(
        incident_id__in=incident_ids, created_at__lte=known_at
    ).order_by("incident_id", "-revision"):
        by_incident[revision.incident_id].append(revision)
    suffix_by_incident: dict[int, tuple[IncidentRevision, ...]] = {}
    suffix_revision_ids: list[int] = []
    for incident_id, revisions_desc in by_incident.items():
        suffix = unchanged_loss_state_revisions(revisions_desc)
        suffix_by_incident[incident_id] = suffix
        suffix_revision_ids.extend(revision.pk for revision in suffix)
    answers_by_revision: dict[int, list[OpenLossAnswer]] = {}
    for answer in OpenLossAnswer.objects.filter(
        revision_id__in=suffix_revision_ids, answered_at__lte=known_at
    ).order_by("-answered_on", "-pk"):
        answers_by_revision.setdefault(answer.revision_id, []).append(answer)
    today = known_at.astimezone(zone).date()
    prompts: list[OpenLossPrompt] = []
    for starts_at, incident_id, effect, stations_count, panels_mwp in active:
        suffix = suffix_by_incident[incident_id]
        suffix_answers = [
            answer for revision in suffix for answer in answers_by_revision.get(revision.pk, ())
        ]
        latest = effective_latest_answer(suffix_answers)
        state = evaluate_open_loss_question(
            latest_answer_on=None if latest is None else latest.answered_on,
            latest_answer_id=None if latest is None else latest.pk,
            today=today,
        )
        if state.kind is not None:
            prompts.append(
                OpenLossPrompt(
                    effect=effect,
                    since=starts_at.astimezone(zone).date(),
                    question=state.kind,
                    panels_mwp=panels_mwp,
                    stations_out_count=stations_count,
                )
            )
    return tuple(prompts)
