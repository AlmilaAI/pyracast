from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from django.db.models import F, OuterRef, Q, QuerySet, Subquery

from pyracast.forecasts.faults import decoding
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentRevision, OutageEffect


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


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("A stored instant is not text.")
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("A stored instant has no UTC offset.")
    return moment


def _moment(value: object) -> datetime | None:
    return None if value is None else _instant(value)


def _panels(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("A stored panel capacity is not a number.")
    if not isfinite(float(value)) or value <= 0:
        raise ValueError("A stored panel capacity is not a finite positive number.")
    return value


def _effect(value: object) -> OutageEffect:
    return OutageEffect(_text(value))


def _stations(value: object) -> tuple[int, ...]:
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


def _recorded(revision: IncidentRevision) -> dict[str, Any]:
    if not isinstance(revision.snapshot, dict):
        raise TypeError("A stored incident revision is not an object.")
    return revision.snapshot


def _evidence(revision: IncidentRevision) -> IncidentEvidence:
    with decoding("incident_revision", revision.pk):
        data = _recorded(revision)
        effect = _effect(data["effect"])
        return IncidentEvidence(
            incident_id=revision.incident_id,
            revision_id=revision.pk,
            revision=revision.revision,
            recorded_at=revision.created_at,
            kind=_text(data["kind"]),
            title=_text(data["title"]),
            notes=_text(data["notes"]),
            starts_at=_instant(data["starts_at"]),
            ends_at=_moment(data["ends_at"]),
            effect=effect,
            stations_out=_stations(data["stations_out"]),
            # Snapshots recorded before effects keep their old figures, which no effect reads.
            available_dc_mw=_panels(data["available_dc_mw"])
            if effect == OutageEffect.REDUCED_CAPACITY
            else None,
            declared_configuration_id=_identifier(data["declared_configuration_id"]),
            cancelled_at=_moment(data["cancelled_at"]),
        )


def _active_within(revision: IncidentRevision, start: datetime, end: datetime) -> bool:
    """Decodes only what decides whether the revision is a live outage overlapping the range."""
    with decoding("incident_revision", revision.pk):
        data = _recorded(revision)
        if _moment(data["cancelled_at"]) is not None:
            return False
        ends_at = _moment(data["ends_at"])
        if ends_at is not None and ends_at <= start:
            return False
        return _instant(data["starts_at"]) < end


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


def open_partial_effects_known_at(plant_id: int, known_at: datetime) -> tuple[str, ...]:
    if known_at.utcoffset() is None:
        raise ValueError("An aware instant is required.")
    effects: set[OutageEffect] = set()
    for revision in _newest_revisions(plant_id, known_at):
        with decoding("incident_revision", revision.pk):
            data = _recorded(revision)
            if _moment(data["cancelled_at"]) is not None or _moment(data["ends_at"]) is not None:
                continue
            effects.add(_effect(data["effect"]))
    return tuple(effect.value for effect in PARTIAL_EFFECTS if effect in effects)


def current_incident_revision_ids(plant_id: int, start: datetime, end: datetime) -> tuple[int, ...]:
    """The newest revision of each live outage overlapping [start, end), whenever recorded."""
    _require_aware_range(start, end)
    return tuple(
        sorted(
            revision.pk
            for revision in _newest_revisions(plant_id, None)
            if _active_within(revision, start, end)
        )
    )


def _require_aware_range(start: datetime, end: datetime, *instants: datetime) -> None:
    if any(x.utcoffset() is None for x in (start, end, *instants)) or end <= start:
        raise ValueError("An aware, nonempty interval and aware instants are required.")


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
