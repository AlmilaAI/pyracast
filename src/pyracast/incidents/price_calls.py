from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Self

from django.db.models import F, Q, QuerySet

from pyracast.incidents.evidence import (
    PRICE_CALL,
    decode_instant,
    decode_moment,
    decode_recorded,
)
from pyracast.incidents.models import (
    WHOLE_PLANT_EFFECTS,
    IncidentKind,
    IncidentRevision,
    PlantIncident,
    PriceStopSetting,
)
from pyracast.plants.intervals import Span, merge_spans, overlaps_any
from pyracast.stored_data import decoding

_HOUR = timedelta(hours=1)
# The basis of every stop of the first rule, which did not name it.
LEARNED_LIMIT = "learned limit"


@dataclass(frozen=True, slots=True)
class PriceCall:
    """Hours in which the system expects a plant to stand, with the reason as a revision keeps it.

    `prices` holds the final price of each hour in TL/MWh by its start, in order.
    """

    rule: str
    limit: Decimal
    pay: Mapping[str, Any]
    prices: tuple[tuple[datetime, Decimal], ...]
    # What the limit rests on, in the words of the rule.
    basis: str = LEARNED_LIMIT
    # The first day from which such stops are not expected any more, by the plant's pay.
    until: datetime | None = None

    @property
    def starts_at(self) -> datetime:
        return self.prices[0][0]

    @property
    def ends_at(self) -> datetime:
        return self.prices[-1][0] + _HOUR

    def runs(self, left_out: Sequence[Span] = ()) -> list[Self]:
        """One call for every unbroken run of the hours outside the given spans."""
        runs: list[list[tuple[datetime, Decimal]]] = []
        for start, price in self.prices:
            if overlaps_any(left_out, start, start + _HOUR):
                continue
            if runs and runs[-1][-1][0] + _HOUR == start:
                runs[-1].append((start, price))
            else:
                runs.append([(start, price)])
        return [replace(self, prices=tuple(run)) for run in runs]

    def as_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "limit": str(self.limit),
            "pay": dict(self.pay),
            "prices": [[start.isoformat(), str(price)] for start, price in self.prices],
            "basis": self.basis,
            **({"until": self.until.isoformat()} if self.until is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            data["rule"],
            Decimal(data["limit"]),
            data["pay"],
            tuple((decode_instant(start), Decimal(price)) for start, price in data["prices"]),
            data.get("basis", LEARNED_LIMIT),
            decode_moment(data.get("until")),
        )


def price_calls_of(rows: Iterable[PlantIncident]) -> dict[int, PriceCall]:
    """The reason of each stop that the system entered, by outage."""
    pks = [row.pk for row in rows if row.automatic]
    calls = {}
    for revision in IncidentRevision.objects.filter(
        incident__in=pks, revision=F("incident__revision")
    ):
        with decoding("incident_revision", revision.pk):
            calls[revision.incident_id] = PriceCall.from_dict(decode_recorded(revision)[PRICE_CALL])
    return calls


def price_stop_setting(plant_id: int) -> PriceStopSetting | None:
    """What a person of the firm chose last."""
    return PriceStopSetting.objects.filter(plant_id=plant_id).order_by("-pk").first()


def latest_price_stop_settings() -> QuerySet[PriceStopSetting]:
    """What was chosen last for each plant."""
    return PriceStopSetting.objects.order_by("plant_id", "-pk").distinct("plant_id")


def hours_people_decided(
    plant_id: int, start: datetime, end: datetime, *, observed: bool = False
) -> list[Span]:
    """The spans between two instants that the system leaves alone: planned by a person, or held
    by any version of a price stop that a person changed or removed. With `observed` also those
    in which a person recorded that the plant stood."""
    rows = PlantIncident.objects.filter(plant_id=plant_id, automatic=False)
    planned = rows.filter(
        Q(cancelled_at__isnull=True) | Q(kind=IncidentKind.PRICE),
        Q(ends_at__isnull=True) | Q(ends_at__gt=start),
        effect__in=WHOLE_PLANT_EFFECTS,
        starts_at__lt=end,
        **({} if observed else {"planned": True}),
    ).values_list("starts_at", "ends_at")
    spans = [(begin, finish or end) for begin, finish in planned]
    for revision in IncidentRevision.objects.filter(
        incident__in=rows.filter(created_by__isnull=True)
    ):
        with decoding("incident_revision", revision.pk):
            data = decode_recorded(revision)
            begin, finish = decode_instant(data["starts_at"]), decode_moment(data["ends_at"])
        if begin < end and (finish is None or finish > start):
            spans.append((begin, finish or end))
    return merge_spans(spans)
