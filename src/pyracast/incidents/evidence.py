from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import JSONObject

from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.models import (
    PARTIAL_EFFECTS,
    UNPROVEN_VERDICTS,
    IncidentRevision,
    OutageEffect,
    OutageReviewStatus,
    StopDecision,
    StopVerdict,
)
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row
from pyracast.plants.standing import ProducingLine, producing_limit_mw
from pyracast.stored_data import DamagedStoredDataError, decoding

# In the snapshot of a revision: why the system expects this stop, see `price_calls`.
PRICE_CALL = "price_call"


@dataclass(frozen=True, slots=True)
class ProvenStop:
    span: Span
    # The start of each reading that proves it.
    proven: tuple[datetime, ...]
    decided_at: datetime
    # An outage on record explains all of it.
    recorded: bool


@dataclass(frozen=True, slots=True)
class FalseZeros:
    """A run of zeros of which a person said that the plant was running all the while."""

    # The hours of the question that was answered; they never change.
    asked: Span
    until: datetime
    # No production has been judged since, so later zeros belong to the run too.
    going_on: bool


@dataclass(frozen=True)
class IncidentEvidence:
    incident_id: int
    revision_id: int
    revision: int
    recorded_at: datetime
    kind: str
    title: str
    notes: str
    starts_at: datetime
    ends_at: datetime | None
    effect: OutageEffect
    stations_out: tuple[int, ...]
    available_dc_mw: float | None
    declared_configuration_id: int
    cancelled_at: datetime | None
    planned: bool = False
    grid_limit_mw: float | None = None
    # Entered by the system for the price: a forecast of a stop, which stays when the plant ran.
    called: bool = False
    read_by_learning: bool = False
    # A forecast of this moment or later learns from the hours of the system's stop again.
    learnt_from: datetime | None = None

    @property
    def stops_plant(self) -> bool:
        return self.effect == OutageEffect.PLANT_STOPPED

    @property
    def only_for_learning(self) -> bool:
        """A stop for the price that the system saw afterwards and had not told."""
        return self.called and not self.planned

    @property
    def effect_unknown(self) -> bool:
        return self.effect == OutageEffect.UNKNOWN

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.starts_at < end and (self.ends_at is None or self.ends_at > start)


def partial_outages(evidence: Iterable[IncidentEvidence]) -> tuple[PartialOutage, ...]:
    return tuple(
        PartialOutage(
            row.starts_at,
            row.ends_at,
            frozenset(row.stations_out),
            row.available_dc_mw,
            grid_limit_mw=row.grid_limit_mw,
        )
        for row in evidence
        if row.cancelled_at is None and row.effect in PARTIAL_EFFECTS
    )


def producing_line(
    rows: Sequence[Row], evidence: Iterable[IncidentEvidence], zone: str
) -> ProducingLine:
    """The line by what the recorded losses of stations and panels left in service."""
    if not rows:
        return ProducingLine(())
    return ProducingLine(
        tuple(
            (
                period.starts_at,
                producing_limit_mw(period.capacity.row, 1 - period.capacity.share_out),
            )
            for period in capacity_timeline(rows, partial_outages(evidence), zone).periods
        )
    )


def decode_instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("A stored instant is not text.")
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("A stored instant has no UTC offset.")
    return moment


def decode_moment(value: object) -> datetime | None:
    return None if value is None else decode_instant(value)


def decode_panels(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("A stored panel capacity is not a number.")
    if not isfinite(float(value)) or value <= 0:
        raise ValueError("A stored panel capacity is not a finite positive number.")
    return value


def decode_grid_limit(value: object) -> float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 <= value < float("inf")
    ):
        raise ValueError("Invalid grid limit.")
    return float(value)


def decode_effect(value: object) -> OutageEffect:
    return OutageEffect(_text(value))


def decode_stations(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or any(
        isinstance(item, bool) or not isinstance(item, int) for item in value
    ):
        raise TypeError("Stored stations are not a list of numbers.")
    if any(number < 1 for number in value) or value != sorted(set(value)):
        raise ValueError("Stored stations are not ascending distinct positive numbers.")
    return tuple(value)


def _identifier(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("A stored identifier is not an integer.")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("A stored field is not text.")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("A stored flag is not true or false.")
    return value


def decode_recorded(revision: IncidentRevision) -> dict[str, Any]:
    if not isinstance(revision.snapshot, dict):
        raise TypeError("A stored incident revision is not an object.")
    return revision.snapshot


def _evidence(revision: IncidentRevision, *, loss_only: bool = False) -> IncidentEvidence:
    with decoding("incident_revision", revision.pk):
        data = decode_recorded(revision)
        if loss_only:
            # A damaged historical title or note cannot change the losses a forecast counted.
            data = {**data, "title": "", "notes": ""}
        return _decode_evidence(
            data,
            incident_id=revision.incident_id,
            revision_id=revision.pk,
            revision=revision.revision,
            recorded_at=revision.created_at,
        )


def decode_scenario_incident(stored: Mapping[str, Any]) -> IncidentEvidence:
    """An outage as the outage scenario of an issued forecast holds it."""
    return _decode_evidence(
        stored,
        incident_id=_identifier(stored["incident_id"]),
        revision_id=_identifier(stored["revision_id"]),
        revision=_identifier(stored["revision"]),
        recorded_at=decode_instant(stored["recorded_at"]),
    )


def _decode_evidence(
    data: Mapping[str, Any],
    *,
    incident_id: int,
    revision_id: int,
    revision: int,
    recorded_at: datetime,
) -> IncidentEvidence:
    effect = decode_effect(data["effect"])
    grid_limit = decode_grid_limit(data.get("grid_limit_mw"))
    if (effect == OutageEffect.GRID_LIMIT) != (grid_limit is not None):
        raise ValueError("Grid limit does not match the recorded effect.")
    return IncidentEvidence(
        grid_limit_mw=grid_limit,
        incident_id=incident_id,
        revision_id=revision_id,
        revision=revision,
        recorded_at=recorded_at,
        kind=_text(data["kind"]),
        title=_text(data["title"]),
        notes=_text(data["notes"]),
        starts_at=decode_instant(data["starts_at"]),
        ends_at=decode_moment(data["ends_at"]),
        effect=effect,
        stations_out=decode_stations(data["stations_out"]),
        # Snapshots recorded before effects keep their old figures, which no effect reads.
        available_dc_mw=decode_panels(data["available_dc_mw"])
        if effect == OutageEffect.REDUCED_CAPACITY
        else None,
        declared_configuration_id=_identifier(data["declared_configuration_id"]),
        cancelled_at=decode_moment(data["cancelled_at"]),
        # Snapshots recorded before planned stops hold only observations.
        planned=_flag(data.get("planned", False)),
        # A revision holds the facts of the call, the scenario of a forecast only the mark.
        called=PRICE_CALL in data or _flag(data.get("called", False)),
        read_by_learning=_flag(data.get("read_by_learning", False)),
        learnt_from=decode_moment(data.get(PRICE_CALL, {}).get("until")),
    )


@dataclass(frozen=True, slots=True)
class IncidentInterval:
    revision_id: int
    starts_at: datetime
    ends_at: datetime | None
    takes_a_part: bool

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.starts_at < end and (self.ends_at is None or self.ends_at > start)


def _active_interval(
    revision: IncidentRevision, start: datetime | None = None
) -> IncidentInterval | None:
    with decoding("incident_revision", revision.pk):
        data = decode_recorded(revision)
        if decode_moment(data["cancelled_at"]) is not None:
            return None
        ends_at = decode_moment(data["ends_at"])
        if start is not None and ends_at is not None and ends_at <= start:
            return None
        return IncidentInterval(
            revision.pk,
            decode_instant(data["starts_at"]),
            ends_at,
            decode_effect(data["effect"]) in PARTIAL_EFFECTS,
        )


def _active_within(revision: IncidentRevision, start: datetime, end: datetime) -> bool:
    interval = _active_interval(revision, start)
    return interval is not None and interval.overlaps(start, end)


def newest_incident_intervals(
    plant_id: int, known_at: datetime, *, start: datetime
) -> tuple[IncidentInterval, ...]:
    return tuple(
        interval
        for revision in _newest_revisions(plant_id, known_at)
        if (interval := _active_interval(revision, start)) is not None
    )


def historical_incident_intervals(
    plant_id: int, cutoffs: set[datetime], start: datetime
) -> dict[datetime, tuple[IncidentInterval, ...] | None]:
    if not cutoffs:
        return {}
    revisions = IncidentRevision.objects.filter(
        incident__plant_id=plant_id, created_at__lte=max(cutoffs)
    ).order_by("-revision")
    history: dict[datetime, tuple[IncidentInterval, ...] | None] = {}
    for cutoff in cutoffs:
        latest: dict[int, IncidentRevision] = {}
        for revision in revisions:
            if revision.created_at <= cutoff:
                latest.setdefault(revision.incident_id, revision)
        try:
            history[cutoff] = tuple(
                interval
                for row in latest.values()
                if (interval := _active_interval(row, start)) is not None
            )
        except DamagedStoredDataError:
            # An unreadable former snapshot cannot prove a pre-pin estimate is current.
            history[cutoff] = None
    return history


def pinned_revisions(plant_id: int, revision_ids: Collection[int]) -> dict[int, IncidentRevision]:
    return IncidentRevision.objects.filter(incident__plant_id=plant_id).in_bulk(revision_ids)


def evidence_of(
    revisions: Mapping[int, IncidentRevision], revision_ids: Collection[int]
) -> tuple[IncidentEvidence, ...]:
    held = [revisions[key] for key in set(revision_ids) if key in revisions]
    if len(held) != len(revision_ids):
        raise ValueError("Incident revision evidence is missing or belongs to another plant.")
    return tuple(_evidence(row) for row in sorted(held, key=lambda row: (row.incident_id, row.pk)))


def pinned_incidents(plant_id: int, revision_ids: list[int]) -> tuple[IncidentEvidence, ...]:
    return evidence_of(pinned_revisions(plant_id, revision_ids), revision_ids)


def partial_loss_revision_ids(plant_id: int) -> frozenset[int]:
    """Every revision, superseded ones too, that takes a part of the plant out."""
    return frozenset(
        IncidentRevision.objects.filter(
            incident__plant_id=plant_id, snapshot__effect__in=PARTIAL_EFFECTS
        ).values_list("pk", flat=True)
    )


def incident_evidence(revision: IncidentRevision) -> IncidentEvidence:
    return _evidence(revision)


def plant_incident_revisions(
    plant_id: int, known_at: datetime
) -> dict[int, tuple[IncidentRevision, ...]]:
    """Every outage revision for `plant_id` recorded by `known_at`, ascending by revision."""
    rows = (
        IncidentRevision.objects.filter(incident__plant_id=plant_id, created_at__lte=known_at)
        .select_related("incident")
        .order_by("incident_id", "revision")
    )
    grouped: dict[int, list[IncidentRevision]] = {}
    for row in rows:
        grouped.setdefault(row.incident_id, []).append(row)
    return {incident_id: tuple(revs) for incident_id, revs in grouped.items()}


def _is_retired(revision: IncidentRevision, start: datetime) -> bool:
    incident = revision.incident
    return revision.revision == incident.revision and (
        incident.cancelled_at is not None
        or (incident.ends_at is not None and incident.ends_at <= start)
    )


def select_incidents_from_revisions(
    revisions_by_incident: Mapping[int, Sequence[IncidentRevision]],
    start: datetime,
    end: datetime,
    known_at: datetime,
    *,
    learning: bool = False,
) -> tuple[IncidentEvidence, ...]:
    """Same contract as `select_incidents`, evaluated over preloaded plant revisions."""
    _require_aware_range(start, end, known_at)
    selected: list[IncidentEvidence] = []
    for incident_id in sorted(revisions_by_incident):
        latest: IncidentRevision | None = None
        for rev in revisions_by_incident[incident_id]:
            if rev.created_at <= known_at:
                latest = rev
        if latest is None or _is_retired(latest, start):
            continue
        if _active_within(latest, start, end):
            selected.append(_evidence(latest))
    return tuple(row for row in selected if learning or not row.only_for_learning)


def select_pinned_incidents_from_revisions(
    revisions_by_id: Mapping[int, IncidentRevision],
    revision_ids: Sequence[int],
    start: datetime,
    end: datetime,
) -> tuple[IncidentEvidence, ...]:
    """Loss evidence without free text, from pinned snapshots active in [start, end)."""
    _require_aware_range(start, end, start)
    return tuple(
        _evidence(revision, loss_only=True)
        for revision_id in dict.fromkeys(revision_ids)
        if (revision := revisions_by_id.get(revision_id)) is not None
        and _active_within(revision, start, end)
    )


def select_incidents(
    plant_id: int,
    start: datetime,
    end: datetime,
    known_at: datetime,
    *,
    learning: bool = False,
) -> tuple[IncidentEvidence, ...]:
    """The newest revision of each outage recorded by `known_at` that overlaps [start, end);
    cancelled outages are dropped, and without `learning` those that only the learning skips."""
    _require_aware_range(start, end, known_at)
    selected = (
        _evidence(revision)
        for revision in relevant_revisions(plant_id, start, known_at)
        if _active_within(revision, start, end)
    )
    return tuple(row for row in selected if learning or not row.only_for_learning)


def relevant_revisions(
    plant_id: int, start: datetime, known_at: datetime
) -> QuerySet[IncidentRevision]:
    # A damaged, retired snapshot cannot affect this range. Only its own revision
    # can prove that, never a later correction or cancellation.
    retired = Q(revision=F("incident__revision")) & (
        Q(incident__cancelled_at__isnull=False) | Q(incident__ends_at__lte=start)
    )
    return _newest_revisions(plant_id, known_at).exclude(retired)


def _require_aware_range(start: datetime, end: datetime, *instants: datetime) -> None:
    if any(x.utcoffset() is None for x in (start, end, *instants)) or end <= start:
        raise ValueError("An aware, nonempty interval and aware instants are required.")


def has_incident_revisions(plant_id: int, known_at: datetime) -> Exists:
    return Exists(
        IncidentRevision.objects.filter(incident__plant_id=plant_id, created_at__lte=known_at)
    )


def _newest_revisions(plant_id: int, known_at: datetime) -> QuerySet[IncidentRevision]:
    known = Q(created_at__lte=known_at)
    latest = (
        IncidentRevision.objects.filter(known, incident_id=OuterRef("incident_id"))
        .order_by("-revision")
        .values("pk")[:1]
    )
    return IncidentRevision.objects.filter(
        known, incident__plant_id=plant_id, pk=Subquery(latest)
    ).order_by("incident_id")


def refused_by(known_at: datetime) -> Q:
    """The answer that the plant was running, given by `known_at` to the question of a stop."""
    return Q(
        candidate__review_status=OutageReviewStatus.REJECTED, candidate__reviewed_at__lte=known_at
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
        .exclude(refused_by(known_at))
        .order_by("starts_at", "pk")
    )
    return [
        ProvenStop(
            (row.starts_at, row.ends_at),
            tuple(datetime.fromisoformat(moment) for moment in row.evidence["proven"]),
            row.decided_at,
            row.verdict == StopVerdict.RECORDED,
        )
        for row in rows
    ]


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
    return StopDecision.objects.filter(refused_by(known_at), plant_id=plant_id).order_by(
        "starts_at", "pk"
    )


def _false_zeros(stops: QuerySet[StopDecision]) -> list[FalseZeros]:
    return [
        FalseZeros((asked_from, asked_until), until, going_on)
        for asked_from, asked_until, until, going_on in stops.values_list(
            "candidate__starts_at", "candidate__observed_through", "ends_at", "still_standing"
        )
    ]
