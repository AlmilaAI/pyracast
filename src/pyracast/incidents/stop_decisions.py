from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Exists, F, Min, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce, JSONObject

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.models import (
    UNPROVEN_VERDICTS,
    WHOLE_PLANT_EFFECTS,
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateKind,
    OutageCandidateStatus,
    OutagePriority,
    OutageReviewStatus,
    PlantIncident,
    StopDecision,
    StopVerdict,
)
from pyracast.metering.market_prices import day_ahead_prices
from pyracast.outage_engine.stops import (
    ENGINE_VERSION,
    Output,
    Proof,
    Reading,
    Span,
    Stop,
    find_stops,
    silenced,
)
from pyracast.plants.stop_checks import request_stop_judgement, stop_evidence_changed

DAY = timedelta(days=1)
# Older stops, which a file of past production brings, no longer change a plan.
RECENT = timedelta(days=7)
OLDER_QUESTIONS = 5


@dataclass(frozen=True, slots=True)
class PlantReadings:
    readings: Sequence[Reading]
    # By the start of each reading: what the meter measured, and what the panels could have made.
    energy_mwh: Mapping[datetime, tuple[float, float]]
    # Days on which a battery or another source fed the meter, so that it cannot prove a stop.
    shared_meter_days: frozenset[date]
    # Hours that were measured, also when the value was wrong or a person has taken it back.
    known: Sequence[Span]


@dataclass(frozen=True, slots=True)
class ProvenStop:
    span: Span
    # The start of each reading that proves it.
    proven: tuple[datetime, ...]
    decided_at: datetime


@dataclass(frozen=True, slots=True)
class FalseZeros:
    """A run of zeros of which a person said that the plant was running all the while."""

    # The hours of the question that was answered; they never change.
    asked: Span
    until: datetime
    # No production has been judged since, so later zeros belong to the run too.
    going_on: bool


@dataclass(slots=True)
class _Judged:
    stop: Stop
    verdict: StopVerdict
    # Open cards for short stops that show nothing but this stop.
    replaced: Sequence[OutageCandidate] = ()
    decision: StopDecision | None = None


def judged_from(plant_id: int, day_start: datetime) -> datetime:
    """The start of the earliest stop that may go on at `day_start`, over the night before it.

    A stop that ended within the day before another began is judged with it: a judgement reads whole
    days, and would cut the hours of a stop that lie before its first one.
    """
    decided = StopDecision.objects.filter(plant_id=plant_id, withdrawn_at__isnull=True)
    refused = decided.filter(
        still_standing=True, candidate__review_status=OutageReviewStatus.REJECTED
    ).aggregate(first=Min("starts_at"))["first"]
    start = min(day_start, refused or day_start)
    latest_first = decided.filter(starts_at__lt=start).order_by("-ends_at")
    for starts_at, ends_at in latest_first.values_list("starts_at", "ends_at"):
        if ends_at <= start - DAY:
            break
        start = min(start, starts_at)
    return min(day_start - DAY, start)


def stop_waiting_for_light(plant_id: int, ended_after: datetime) -> datetime | None:
    """The start of the earliest recent stop that too few satellites saw to prove it."""
    return (
        StopDecision.objects.filter(
            plant_id=plant_id,
            withdrawn_at__isnull=True,
            verdict=StopVerdict.LIGHT_MISSING,
            ends_at__gt=ended_after,
        )
        .order_by("starts_at")
        .values_list("starts_at", flat=True)
        .first()
    )


def proven_stops(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> list[ProvenStop]:
    """The proven stops between two moments, whatever their cause, not withdrawn by `known_at`.

    A later judgement rewrites `decided_at`, so a stop decided after `known_at` is among them.
    """
    rows = (
        StopDecision.objects.filter(
            Q(withdrawn_at__isnull=True) | Q(withdrawn_at__gt=known_at),
            plant_id=plant_id,
            starts_at__lt=end,
            ends_at__gt=start,
        )
        .exclude(verdict__in=(*UNPROVEN_VERDICTS, StopVerdict.SHARED_METER))
        # A stop that a record explains may never have been proven itself.
        .exclude(evidence__proven=[])
        .exclude(_refused_by(known_at))
        .order_by("starts_at", "pk")
    )
    return [
        ProvenStop(
            (row.starts_at, row.ends_at),
            tuple(datetime.fromisoformat(moment) for moment in row.evidence["proven"]),
            row.decided_at,
        )
        for row in rows
    ]


def _refused_by(known_at: datetime) -> Q:
    return Q(
        candidate__review_status=OutageReviewStatus.REJECTED, candidate__reviewed_at__lte=known_at
    )


def false_zeros(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> list[FalseZeros]:
    """The runs of zeros between two moments that a person had explained by `known_at`."""
    return _false_zeros(
        _refused_stops(plant_id, known_at).filter(starts_at__lt=end, ends_at__gt=start)
    )


def every_false_zeros(plant_id: int, known_at: datetime) -> list[FalseZeros]:
    """The runs of all times: one that is going on reaches past the hours judged so far."""
    return _false_zeros(_refused_stops(plant_id, known_at))


def every_false_zeros_subquery(plant_id: int, known_at: datetime) -> ArraySubquery:
    """`every_false_zeros` as a column beside another read; see `decode_false_zeros`."""
    return ArraySubquery(
        _refused_stops(plant_id, known_at).values(
            item=JSONObject(
                asked_from=F("candidate__starts_at"),
                asked_until=F("candidate__observed_through"),
                until=F("ends_at"),
                going_on=F("still_standing"),
            )
        )
    )


def decode_false_zeros(rows: Iterable[Mapping[str, Any]]) -> list[FalseZeros]:
    return [
        FalseZeros(
            (datetime.fromisoformat(row["asked_from"]), datetime.fromisoformat(row["asked_until"])),
            datetime.fromisoformat(row["until"]),
            row["going_on"],
        )
        for row in rows
    ]


def _refused_stops(plant_id: int, known_at: datetime) -> QuerySet[StopDecision]:
    return StopDecision.objects.filter(_refused_by(known_at), plant_id=plant_id).order_by(
        "starts_at", "pk"
    )


def _false_zeros(stops: QuerySet[StopDecision]) -> list[FalseZeros]:
    return [
        FalseZeros((asked_from, asked_until), until, going_on)
        for asked_from, asked_until, until, going_on in stops.values_list(
            "candidate__starts_at", "candidate__observed_through", "ends_at", "still_standing"
        )
    ]


def plants_with_readings_missing() -> QuerySet[StopDecision, int]:
    """Plants whose meter still sends zeros although a person said that they are running."""
    recorded = PlantIncident.objects.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gte=OuterRef("ends_at")),
        plant_id=OuterRef("plant_id"),
        effect__in=WHOLE_PLANT_EFFECTS,
        planned=False,
        cancelled_at__isnull=True,
    )
    return (
        StopDecision.objects.filter(
            ~Exists(recorded),
            still_standing=True,
            withdrawn_at__isnull=True,
            candidate__review_status=OutageReviewStatus.REJECTED,
        )
        .values_list("plant_id", flat=True)
        .distinct()
    )


def stop_refused(card: OutageCandidate) -> None:
    """The plant was running: the run of zeros goes on until a judgement finds production."""
    StopDecision.objects.filter(candidate=card).update(still_standing=True)


def whole_plant_record_changed(plant_id: int, starts_at: datetime, now: datetime) -> None:
    """Judge decided stops again after a person recorded, changed or cancelled their hours."""
    if (first := _first_decided_after(plant_id, starts_at)) is not None:
        request_stop_judgement(plant_id, first, now)


def capacity_behind_stops_changed(plant_id: int, since: datetime, now: datetime) -> None:
    """Judge decided stops again after the capacity or another source behind the meter changed."""
    if (first := _first_decided_after(plant_id, since)) is not None:
        stop_evidence_changed(plant_id, first, now)


def _first_decided_after(plant_id: int, moment: datetime) -> datetime | None:
    return (
        StopDecision.objects.filter(
            plant_id=plant_id, withdrawn_at__isnull=True, ends_at__gt=moment
        )
        .order_by("starts_at")
        .values_list("starts_at", flat=True)
        .first()
    )


def decide_stops(plant_id: int, measured: PlantReadings, now: datetime) -> None:
    """Store what becomes of every stop in the readings; the caller holds the plant lock."""
    held = StopDecision.objects.filter(
        plant_id=plant_id,
        withdrawn_at__isnull=True,
        ends_at__gt=measured.readings[0].starts_at,
        starts_at__lt=measured.readings[-1].ends_at,
    ).select_related("candidate")
    # What a person answered stays as it was asked, whatever the meter says later.
    answered = [row for row in held if _answered(row)]
    unanswered = [row for row in held if not _answered(row)]
    found = _judge(plant_id, measured, now)
    for row in answered:
        if _refused(row):
            _follow_refused(row, [item.stop for item in found], measured.readings)
    judged = [
        item
        for item in found
        if not _touches(item.stop, [(row.starts_at, row.ends_at) for row in answered])
    ]
    for row in unanswered:
        for item in judged:
            if item.decision is None and _touches(item.stop, [(row.starts_at, row.ends_at)]):
                item.decision = row
                break
        else:
            # A paused market takes every reading away; that says nothing about the stop.
            if any(_overlap((row.starts_at, row.ends_at), span) for span in measured.known):
                _withdraw(row, now)
    _limit_older_questions(plant_id, judged, measured, now)
    for item in judged:
        _store(plant_id, item, measured, now)


def _answered(row: StopDecision) -> bool:
    return row.candidate is not None and row.candidate.review_status != OutageReviewStatus.PENDING


def _refused(row: StopDecision) -> bool:
    return row.candidate is not None and row.candidate.review_status == OutageReviewStatus.REJECTED


def _follow_refused(row: StopDecision, stops: Iterable[Stop], readings: Sequence[Reading]) -> None:
    """A refusal speaks for the whole run of zeros, over silence and dim days, until production.

    A run that production has ended stays as it was while the reading that ended it is missing.
    """
    if not row.still_standing and _output_at(row.ends_at, readings) is Output.MISSING:
        return
    producing = [reading.starts_at for reading in readings if reading.output is Output.PRODUCING]
    ends_at = row.ends_at
    # The end of the last zeros that still belong to the run; a late file may have replaced some.
    last_zero = row.starts_at
    for stop in stops:
        if stop.ends_at <= row.starts_at:
            continue
        if _touches(stop, [(row.starts_at, ends_at)]) or not any(
            last_zero <= start < stop.starts_at for start in producing
        ):
            last_zero = stop.ends_at
            ends_at = max(ends_at, last_zero)
    back = next((start for start in producing if start >= last_zero), None)
    if back is not None:
        ends_at = max(ends_at, back)
    if (row.ends_at, row.still_standing) != (ends_at, back is None):
        row.ends_at, row.still_standing = ends_at, back is None
        row.save(update_fields=("ends_at", "still_standing"))


def _output_at(moment: datetime, readings: Sequence[Reading]) -> Output:
    return next(
        (row.output for row in readings if row.starts_at <= moment < row.ends_at), Output.MISSING
    )


def _judge(plant_id: int, measured: PlantReadings, now: datetime) -> list[_Judged]:
    first, last = measured.readings[0].starts_at, measured.readings[-1].ends_at
    recorded = _recorded_spans(plant_id, first, last, now)
    left = find_stops(silenced(measured.readings, recorded))
    # Only hours that are proven without the recorded ones are worth another question.
    asking_more = [stop.span for stop in left if stop.proof is Proof.PROVEN]
    explained = [
        stop
        for stop in (find_stops(measured.readings) if recorded else ())
        if _touches(stop, recorded) and not _touches(stop, asking_more)
    ]
    refused, open_cards = _short_stop_cards(plant_id, first, last)
    asking_wider = [
        (card.starts_at, card.ends_at or card.observed_through)
        for card in open_cards
        if not any(_shows_only(card, stop) for stop in left)
    ]

    def verdict(stop: Stop) -> StopVerdict:
        if stop.proof is not Proof.PROVEN:
            return StopVerdict(stop.proof.value)
        if measured.shared_meter_days.intersection(row.day for row in stop.standing):
            return StopVerdict.SHARED_METER
        if _touches(stop, refused):
            return StopVerdict.ANSWERED
        if _touches(stop, asking_wider):
            return StopVerdict.OPEN_QUESTION
        return StopVerdict.PRICE if _priced_at_zero(stop) else StopVerdict.ASKED

    judged = [_Judged(stop, StopVerdict.RECORDED) for stop in explained]
    spans = [stop.span for stop in explained]
    judged += [
        _Judged(stop, verdict(stop), [card for card in open_cards if _shows_only(card, stop)])
        for stop in left
        if not _touches(stop, spans)
    ]
    return sorted(judged, key=lambda item: item.stop.starts_at)


def _stands_still(stop: Stop) -> bool:
    return stop.until_dusk and not stop.resumed


def _overlap(one: Span, other: Span) -> bool:
    return one[0] < other[1] and one[1] > other[0]


def _touches(stop: Stop, spans: Iterable[Span]) -> bool:
    return any(_overlap(stop.span, span) for span in spans)


def _recorded_spans(plant_id: int, first: datetime, last: datetime, now: datetime) -> list[Span]:
    """Hours for which a person stated that the whole plant stood, or took that back."""
    records = (
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=first),
            plant_id=plant_id,
            effect__in=WHOLE_PLANT_EFFECTS,
            starts_at__lt=last,
        )
        # A cancelled plan says nothing about a stop that came all the same.
        .exclude(planned=True, cancelled_at__isnull=False)
        .values_list("starts_at", Coalesce("ends_at", now))
    )
    return [(start, end) for start, end in records if start < end]


def _shows_only(card: OutageCandidate, stop: Stop) -> bool:
    return bool(card.tracked_support) and all(
        _touches(stop, [(datetime.fromisoformat(start), datetime.fromisoformat(end))])
        for start, end in card.tracked_support
    )


def _short_stop_cards(
    plant_id: int, first: datetime, last: datetime
) -> tuple[list[Span], list[OutageCandidate]]:
    """The hours a person refused on cards for short stops, and the cards still open."""
    refused: list[Span] = []
    still_open: list[OutageCandidate] = []
    cards = (
        OutageCandidate.objects.filter(
            plant_id=plant_id,
            kind=OutageCandidateKind.SHORT_STOP,
            retired_at__isnull=True,
            review_status__in=(OutageReviewStatus.PENDING, OutageReviewStatus.REJECTED),
            starts_at__lt=last,
        )
        .annotate(through=Coalesce("ends_at", "observed_through"))
        .filter(through__gt=first)
    )
    for card in cards:
        if card.review_status == OutageReviewStatus.REJECTED:
            refused.append((card.starts_at, card.ends_at or card.observed_through))
        else:
            still_open.append(card)
    return refused, still_open


def _priced_at_zero(stop: Stop) -> bool:
    """Whether most of the proven time was worth nothing on the market, a reason to stand."""
    days = {reading.starts_at.astimezone(MARKET_ZONE).date() for reading in stop.proven}
    worthless = [
        (price.starts_at, price.starts_at + timedelta(hours=1))
        for day in days
        for price in day_ahead_prices(day)
        if price.price <= 0
    ]
    unpaid = sum(
        any(_overlap((reading.starts_at, reading.ends_at), hour) for hour in worthless)
        for reading in stop.proven
    )
    return unpaid * 2 > len(stop.proven)


def _limit_older_questions(
    plant_id: int, judged: Sequence[_Judged], measured: PlantReadings, now: datetime
) -> None:
    older = [
        item
        for item in judged
        if item.verdict is StopVerdict.ASKED and item.stop.ends_at <= now - RECENT
    ]
    fresh = [item for item in older if item.decision is None or item.decision.candidate is None]
    already_open = OutageCandidate.objects.filter(
        plant_id=plant_id,
        kind=OutageCandidateKind.FULL_STOP,
        review_status=OutageReviewStatus.PENDING,
        retired_at__isnull=True,
        observed_through__lte=now - RECENT,
    ).count()
    fresh.sort(key=lambda item: _energy(item.stop, measured)[1], reverse=True)
    for item in fresh[max(OLDER_QUESTIONS - already_open, 0) :]:
        item.verdict = StopVerdict.OLDER


def _energy(stop: Stop, measured: PlantReadings) -> tuple[float, float]:
    pairs = [measured.energy_mwh[reading.starts_at] for reading in stop.standing]
    return max(sum(pair[0] for pair in pairs), 0.0), sum(pair[1] for pair in pairs)


def _store(plant_id: int, judged: _Judged, measured: PlantReadings, now: datetime) -> None:
    stop, verdict = judged.stop, judged.verdict
    actual_mwh, expected_mwh = _energy(stop, measured)
    # The verdict of a recorded stop does not show that its clock was doubted.
    proven = stop.proven if stop.proof is Proof.PROVEN else ()
    row = judged.decision or StopDecision(plant_id=plant_id)
    values: dict[str, object] = {
        "starts_at": stop.starts_at,
        "ends_at": stop.ends_at,
        "still_standing": _stands_still(stop),
        "verdict": verdict,
        "engine_version": ENGINE_VERSION,
        "evidence": {
            "proven": [reading.starts_at.isoformat() for reading in proven],
            "light_wm2": [list(reading.light_wm2) for reading in proven],
            "actual_mwh": round(actual_mwh, 3),
            "expected_mwh": round(expected_mwh, 3),
        },
    }
    if verdict in (StopVerdict.ASKED, StopVerdict.PRICE):
        for replaced in judged.replaced:
            _retire(replaced, now)
    card = row.candidate
    if verdict is StopVerdict.ASKED:
        row.candidate = _ask(plant_id, card, stop, actual_mwh, expected_mwh, now)
    elif card is not None:
        _retire(card, now)
        row.candidate = None
    if row.pk is None or any(getattr(row, name) != value for name, value in values.items()):
        for name, value in values.items():
            setattr(row, name, value)
        row.decided_at = now
        row.save()


def _ask(
    plant_id: int,
    card: OutageCandidate | None,
    stop: Stop,
    actual_mwh: float,
    expected_mwh: float,
    now: datetime,
) -> OutageCandidate:
    values: dict[str, object] = {
        "status": OutageCandidateStatus.RECOVERED
        if stop.resumed
        else OutageCandidateStatus.ONGOING,
        "starts_at": stop.starts_at,
        "ends_at": stop.ends_at if stop.resumed else None,
        "observed_through": stop.ends_at,
        "actual_mwh": actual_mwh,
        "expected_mwh": expected_mwh,
        "severity": max(1 - actual_mwh / expected_mwh, 0.0),
    }
    if card is None:
        card = OutageCandidate(
            plant_id=plant_id,
            kind=OutageCandidateKind.FULL_STOP,
            priority=OutagePriority.RED,
            evidence={},
            revision=0,
        )
    elif all(getattr(card, name) == value for name, value in values.items()):
        return card
    support = [[stop.starts_at.isoformat(), stop.ends_at.isoformat()]]
    for name, value in values.items():
        setattr(card, name, value)
    card.algorithm_version = ENGINE_VERSION
    card.evidence_start = card.tracked_from = stop.starts_at
    card.evidence_end = card.tracked_through = stop.ends_at
    card.tracked_support = support
    card.evaluated_at = now
    card.revision += 1
    card.save()
    OutageCandidateEvidence.objects.create(candidate=card, revision=card.revision, support=support)
    return card


def _withdraw(row: StopDecision, now: datetime) -> None:
    if row.candidate is not None:
        _retire(row.candidate, now)
    row.withdrawn_at = now
    row.save(update_fields=("withdrawn_at",))


def _retire(card: OutageCandidate, now: datetime) -> None:
    card.retired_at = now
    card.save(update_fields=("retired_at",))
