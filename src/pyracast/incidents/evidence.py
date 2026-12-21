from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from pyracast.forecasts.faults import DamagedStoredDataError, decoding
from pyracast.incidents.models import IncidentRevision, OutageEffect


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

    @property
    def stops_plant(self) -> bool:
        return self.effect == OutageEffect.PLANT_STOPPED

    @property
    def effect_unknown(self) -> bool:
        return self.effect == OutageEffect.UNKNOWN

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.starts_at < end and (self.ends_at is None or self.ends_at > start)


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


def decode_recorded(revision: IncidentRevision) -> dict[str, Any]:
    if not isinstance(revision.snapshot, dict):
        raise TypeError("A stored incident revision is not an object.")
    return revision.snapshot


def _evidence(revision: IncidentRevision) -> IncidentEvidence:
    with decoding("incident_revision", revision.pk):
        data = decode_recorded(revision)
        effect = decode_effect(data["effect"])
        return IncidentEvidence(
            incident_id=revision.incident_id,
            revision_id=revision.pk,
            revision=revision.revision,
            recorded_at=revision.created_at,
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
        )


@dataclass(frozen=True, slots=True)
class IncidentInterval:
    revision_id: int
    starts_at: datetime
    ends_at: datetime | None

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
        return IncidentInterval(revision.pk, decode_instant(data["starts_at"]), ends_at)


def _active_within(revision: IncidentRevision, start: datetime, end: datetime) -> bool:
    interval = _active_interval(revision, start)
    return interval is not None and interval.overlaps(start, end)


def newest_incident_intervals(
    plant_id: int, known_at: datetime | None = None, *, start: datetime | None = None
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


def pinned_incidents(plant_id: int, revision_ids: list[int]) -> tuple[IncidentEvidence, ...]:
    revisions = list(
        IncidentRevision.objects.filter(incident__plant_id=plant_id, pk__in=revision_ids).order_by(
            "incident_id"
        )
    )
    if len(revisions) != len(revision_ids):
        raise ValueError("Incident revision evidence is missing or belongs to another plant.")
    return tuple(_evidence(revision) for revision in revisions)


def select_incidents(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[IncidentEvidence, ...]:
    """The newest revision of each outage recorded by `known_at` that overlaps [start, end);
    cancelled outages are dropped."""
    _require_aware_range(start, end, known_at)
    # A damaged, retired snapshot cannot affect this range. Only its own revision
    # can prove that, never a later correction or cancellation.
    retired = Q(revision=F("incident__revision")) & (
        Q(incident__cancelled_at__isnull=False) | Q(incident__ends_at__lte=start)
    )
    return tuple(
        _evidence(revision)
        for revision in _newest_revisions(plant_id, known_at).exclude(retired)
        if _active_within(revision, start, end)
    )


def select_incidents_by_limits[K](
    plant_id: int, windows: Mapping[K, tuple[datetime, datetime, datetime]]
) -> dict[K, tuple[IncidentEvidence, ...]]:
    """Batch-select active overlapping outages per (start, end, known_at) window in one query."""
    if not windows:
        return {}
    for start, end, known_at in windows.values():
        _require_aware_range(start, end, known_at)
    max_known_at = max(known_at for _, _, known_at in windows.values())
    # Never apply SQL retirement filtering here: a later cancelling revision must stay visible
    # so earlier limits still see the active revision while later limits see the cancellation.
    revisions_by_incident: defaultdict[int, list[IncidentRevision]] = defaultdict(list)
    for revision in IncidentRevision.objects.filter(
        incident__plant_id=plant_id, created_at__lte=max_known_at
    ).order_by("incident_id", "-revision"):
        revisions_by_incident[revision.incident_id].append(revision)
    decoded: dict[int, IncidentEvidence] = {}
    selected: dict[K, tuple[IncidentEvidence, ...]] = {}
    for key, (start, end, known_at) in windows.items():
        rows: list[IncidentEvidence] = []
        for revisions in revisions_by_incident.values():
            latest = next((rev for rev in revisions if rev.created_at <= known_at), None)
            if latest is None or not _active_within(latest, start, end):
                continue
            evidence = decoded.get(latest.pk)
            if evidence is None:
                evidence = _evidence(latest)
                decoded[latest.pk] = evidence
            rows.append(evidence)
        selected[key] = tuple(rows)
    return selected


def current_incident_revision_ids(plant_id: int, start: datetime, end: datetime) -> tuple[int, ...]:
    """The newest revision of each live outage overlapping [start, end), whenever recorded."""
    _require_aware_range(start, end)
    return tuple(
        sorted(
            interval.revision_id
            for interval in newest_incident_intervals(plant_id, start=start)
            if interval.overlaps(start, end)
        )
    )


def _require_aware_range(start: datetime, end: datetime, *instants: datetime) -> None:
    if any(x.utcoffset() is None for x in (start, end, *instants)) or end <= start:
        raise ValueError("An aware, nonempty interval and aware instants are required.")


def has_incident_revisions(plant_id: int, known_at: datetime) -> Exists:
    return Exists(
        IncidentRevision.objects.filter(incident__plant_id=plant_id, created_at__lte=known_at)
    )


def _newest_revisions(plant_id: int, known_at: datetime | None) -> QuerySet[IncidentRevision]:
    known = Q() if known_at is None else Q(created_at__lte=known_at)
    latest = (
        IncidentRevision.objects.filter(known, incident_id=OuterRef("incident_id"))
        .order_by("-revision")
        .values("pk")[:1]
    )
    return IncidentRevision.objects.filter(
        known, incident__plant_id=plant_id, pk=Subquery(latest)
    ).order_by("incident_id")
