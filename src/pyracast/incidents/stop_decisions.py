from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.models import (
    ONLY_SEEN,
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
from pyracast.plants.intervals import merge_spans
from pyracast.plants.models import Plant
from pyracast.plants.regime import latest_regime, paid_market_price, regime_rows
from pyracast.plants.stop_checks import (
    on_seen_evidence,
    request_stop_judgement,
    stop_evidence_changed,
)
from pyracast.regions.customer_order import customer_regions, region_ids

DAY = timedelta(days=1)
# Older stops, which a file of past production brings, no longer change a plan.
RECENT = timedelta(days=7)
# TL/MWh. A stop for the price may outlast the hours the system expected; at a dearer hour the
# plant would have run.
DEAR_PRICE = 500


@dataclass(frozen=True, slots=True)
class PlantReadings:
    readings: Sequence[Reading]
    # By the start of each reading: what the meter measured, and what the panels could have made.
    energy_mwh: Mapping[datetime, tuple[float, float]]
    # Days on which a battery or another source fed the meter, so that it cannot prove a stop.
    shared_meter_days: frozenset[date]
    # Hours that were measured, also when the value was wrong or a person has taken it back.
    known: Sequence[Span]


@dataclass(slots=True)
class _Judged:
    stop: Stop
    verdict: StopVerdict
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


def unproven_stops(plant_id: int, starts_after: datetime) -> list[Span]:
    """Stops that other light may prove, in time order."""
    return list(
        StopDecision.objects.filter(
            plant_id=plant_id,
            withdrawn_at__isnull=True,
            verdict__in=(StopVerdict.LIGHT_MISSING, StopVerdict.LIGHT_DISPUTED),
            starts_at__gte=starts_after,
        )
        .order_by("starts_at")
        .values_list("starts_at", "ends_at")
    )


def light_that_proved(plant_id: int, since: datetime) -> dict[datetime, Sequence[float | None]]:
    """What the satellites saw in each UTC hour by which a standing decision is proven."""
    decided = StopDecision.objects.filter(
        plant_id=plant_id, withdrawn_at__isnull=True, ends_at__gt=since
    )
    return {
        datetime.fromisoformat(start).astimezone(UTC).replace(minute=0): seen
        for evidence in decided.values_list("evidence", flat=True)
        for start, seen in zip(evidence["proven"], evidence["light_wm2"], strict=True)
    }


def plants_with_readings_missing() -> QuerySet[StopDecision, int]:
    """Plants whose meter still sends zeros although a person said that they are running."""
    recorded = PlantIncident.objects.filter(
        Q(effect__in=WHOLE_PLANT_EFFECTS)
        | Q(grid_limit_mw=0, plant__current_configuration__measurement_basis="net_export"),
        Q(ends_at__isnull=True) | Q(ends_at__gte=OuterRef("ends_at")),
        plant_id=OuterRef("plant_id"),
        planned=False,
        automatic=False,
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


def question_cutoff(now: datetime) -> datetime:
    return now.astimezone(UTC) - RECENT


def _recent(now: datetime) -> Q:
    return Q(observed_through__gt=question_cutoff(now))


def visible_candidates(now: datetime) -> QuerySet[OutageCandidate]:
    return OutageCandidate.objects.filter(
        ~Q(kind=OutageCandidateKind.FULL_STOP)
        | (
            on_seen_evidence("observed_through")
            & (~Q(review_status=OutageReviewStatus.PENDING) | _recent(now))
        ),
        retired_at__isnull=True,
    )


# The card still is what a standing decision asks; `_withdraw` and `_store` part every other one.
_STILL_HELD = Q(stop_decision__isnull=False, stop_decision__withdrawn_at__isnull=True)


def settle_unseen_stop_questions(now: datetime) -> None:
    seen = Q(plant__region__in=region_ids(customer_regions()))
    eligible = _recent(now) & (~Q(status=OutageCandidateStatus.RECOVERED) | seen)
    moved = OutageCandidate.objects.filter(
        Q(~eligible, retired_at=None)
        | Q(eligible, on_seen_evidence("observed_through"), retired_at__isnull=False),
        _STILL_HELD,
        kind=OutageCandidateKind.FULL_STOP,
        review_status=OutageReviewStatus.PENDING,
    )
    for plant_id in moved.values_list("plant_id", flat=True).distinct().order_by("plant_id"):
        _move_questions(moved.filter(plant_id=plant_id), plant_id, now)


@transaction.atomic
def _move_questions(moved: QuerySet[OutageCandidate], plant_id: int, now: datetime) -> None:
    # A judgement of the stops and a person's answer hold this row; a busy plant waits a cycle.
    held = Plant.objects.select_for_update(of=("self",), skip_locked=True).filter(pk=plant_id)
    if held.first() is None:
        return
    found = list(moved.values_list("pk", "retired_at"))
    for retired_at, ids in (
        (now, [pk for pk, was in found if was is None]),
        (None, [pk for pk, was in found if was is not None]),
    ):
        OutageCandidate.objects.filter(pk__in=ids).update(retired_at=retired_at)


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
    whole = find_stops(measured.readings) if recorded else ()
    called = _called_spans(plant_id, first, last) if recorded else []
    for_the_price = [stop.span for stop in whole if _touches(stop, called)]
    # Only hours that are proven without the recorded ones are worth another question.
    asking_more = [
        stop.span
        for stop in left
        if stop.proof is Proof.PROVEN
        and not (_touches(stop, for_the_price) and _priced_at_most(stop, DEAR_PRICE))
    ]
    explained = [
        stop for stop in whole if _touches(stop, recorded) and not _touches(stop, asking_more)
    ]

    def verdict(stop: Stop) -> StopVerdict:
        if stop.proof is not Proof.PROVEN:
            return StopVerdict(stop.proof.value)
        if measured.shared_meter_days.intersection(row.day for row in stop.standing):
            return StopVerdict.SHARED_METER
        return StopVerdict.PRICE if _stood_for_the_price(plant_id, stop) else StopVerdict.ASKED

    judged = [_Judged(stop, StopVerdict.RECORDED) for stop in explained]
    spans = [stop.span for stop in explained]
    judged += [_Judged(stop, verdict(stop)) for stop in left if not _touches(stop, spans)]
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
            Q(effect__in=WHOLE_PLANT_EFFECTS)
            | Q(
                grid_limit_mw=0,
                cancelled_at__isnull=True,
                plant__current_configuration__measurement_basis="net_export",
            ),
            plant_id=plant_id,
            starts_at__lt=last,
        )
        # A cancelled plan says nothing about a stop that came all the same.
        .exclude(ONLY_SEEN | Q(planned=True, cancelled_at__isnull=False))
        .values_list("starts_at", Coalesce("ends_at", now))
    )
    return [(start, end) for start, end in records if start < end]


def _called_spans(plant_id: int, first: datetime, last: datetime) -> list[Span]:
    """Hours in which the system expected the plant to stand for the price."""
    rows = PlantIncident.objects.filter(
        plant_id=plant_id,
        automatic=True,
        cancelled_at__isnull=True,
        starts_at__lt=last,
        ends_at__gt=first,
    ).values_list("starts_at", "ends_at")
    return [(start, end) for start, end in rows if end is not None]


def _priced_at_most(stop: Stop, limit: int) -> bool:
    days = {reading.starts_at.astimezone(MARKET_ZONE).date() for reading in stop.standing}
    cheap = merge_spans(
        (price.starts_at, price.starts_at + timedelta(hours=1))
        for day in days
        for price in day_ahead_prices(day)
        if price.price <= limit
    )
    return all(
        any(start <= reading.starts_at and reading.ends_at <= end for start, end in cheap)
        for reading in stop.standing
    )


def _stood_for_the_price(plant_id: int, stop: Stop) -> bool:
    """Whether most of the proven time was worth nothing to a plant paid the market price."""
    return _priced_at_zero(stop) and _paid_market_price(
        plant_id, {row.day for row in stop.standing}
    )


def _paid_market_price(plant_id: int, days: Iterable[date]) -> bool:
    regime = latest_regime(plant_id)
    rows = regime_rows(regime) if regime else ()
    return all(paid_market_price(rows, day) for day in days)


def _priced_at_zero(stop: Stop) -> bool:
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
    card = row.candidate
    if verdict is StopVerdict.ASKED and stop.ends_at <= question_cutoff(now):
        # A replay of unchanged evidence preserves the original decision and its question.
        if card is not None and all(getattr(row, name) == value for name, value in values.items()):
            _retire(card, now)
            return
        values["verdict"] = StopVerdict.OLDER
    elif verdict is StopVerdict.ASKED:
        row.candidate = _ask(plant_id, card, stop, actual_mwh, expected_mwh, now)
    if values["verdict"] != StopVerdict.ASKED and card is not None:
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
    card.retired_at = None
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
    if card.retired_at is not None:
        return
    card.retired_at = now
    card.save(update_fields=("retired_at",))
