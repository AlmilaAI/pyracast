"""Paired Istanbul hour starts. Positive offsets mean early provisional production."""

from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from math import fsum, isclose, isfinite
from statistics import median

# Only the one- and two-hour early feeds improved held-out day-ahead error.
PROVEN_OFFSETS = frozenset({1, 2})
RULE = "paired-solar-v2"


@dataclass(frozen=True, slots=True)
class Observation:
    provisional: bool
    visible: bool
    settled: bool
    dark: bool
    lead: float | None
    settlement_lead: float | None
    vote: int | None
    provisional_mwh: float | None
    settlement_mwh: float | None

    @property
    def comparable(self) -> bool:
        return self.lead is not None and self.settlement_lead is not None


def _total(values: Sequence[float]) -> float | None:
    if len(values) != 24 or not all(isfinite(v) and v >= 0 for v in values):
        return None
    return sum(values)


def _lead(values: Sequence[float], total: float | None, noon: float) -> float | None:
    if not total or sum(v > 0 for v in values) < 4:
        return None
    return noon - fsum((h + 0.5) * v for h, v in enumerate(values)) / total


def _vote(a: Sequence[float], b: Sequence[float], difference: float) -> int | None:
    losses = {k: fsum(abs(a[(h - k) % 24] - v) for h, v in enumerate(b)) for k in range(-3, 4)}
    k = min(losses, key=losses.__getitem__)
    best = losses[k]
    if (
        best > 0.20
        or abs(difference - k) > 0.25
        or (k and best > losses[0] / 2)
        or any(isclose(best, loss, abs_tol=1e-12) for other, loss in losses.items() if other != k)
        or any(v and not 0 <= h + k < 24 for h, v in enumerate(a))
    ):
        return None
    return k


def assess(
    provisional: Sequence[float], settlement: Sequence[float], daylight: tuple[float, float]
) -> Observation:
    """Daylight boundaries in fractional hours since local midnight."""
    rise, setting = daylight
    noon = (rise + setting) / 2
    a, b = _total(provisional), _total(settlement)
    lead = _lead(provisional, a, noon)
    reference = _lead(settlement, b, noon)
    dark = bool(
        b and fsum(v for h, v in enumerate(settlement) if h + 1 <= rise or h >= setting) > 0.1 * b
    )
    vote = None
    if a and b and lead is not None and reference is not None:
        vote = _vote([v / a for v in provisional], [v / b for v in settlement], lead - reference)
    return Observation(
        len(provisional) > 0, len(settlement) > 0, b is not None, dark, lead, reference, vote, a, b
    )


def month_shift(days: Sequence[Observation]) -> int | None:
    pairs = [d for d in days if d.comparable]
    if len(pairs) < 7 or any(d.dark for d in days):
        return None
    votes = Counter(d.vote for d in pairs)
    k, count = votes.most_common(1)[0]
    if (
        k is None
        or 5 * count < 4 * len(pairs)
        or abs(median(d.settlement_lead for d in pairs if d.settlement_lead is not None)) >= 0.5
        or abs(median(d.lead for d in pairs if d.lead is not None) - k) >= 0.5
    ):
        return None
    return k


@dataclass(frozen=True)
class Decision:
    suspect: dict[date, int]
    support: dict[date, tuple[date, ...]]
    since: date | None
    # A suspect day remains excluded until the day that proves recovery.
    released: dict[date, date]


def previous(month: date) -> date:
    return (month.replace(day=1) - timedelta(days=1)).replace(day=1)


def decision(
    observations: Mapping[date, Observation], through: date, offsets: frozenset[int]
) -> Decision:
    """Rebuild each episode from the visible editions, truncating before dating recovery."""
    suspect: dict[date, int] = {}
    support: dict[date, tuple[date, ...]] = {}
    months: dict[date, list[date]] = {}
    recent: deque[tuple[date, float]] = deque(maxlen=3)
    since = month = anchor = None
    shifted = last_vote = None
    released: dict[date, date] = {}
    recovered = date.min
    for day in sorted(d for d in observations if d <= through):
        row = observations[day]
        if month != day.replace(day=1):
            month = day.replace(day=1)
            prior = previous(month)
            anchor = prior if prior in months else previous(prior)
            dates = months.get(anchor, [])
            shifted = month_shift([observations[d] for d in dates])
            if shifted and dates[0] <= recovered:
                fresh = [observations[d] for d in dates if d > recovered]
                if month_shift(fresh) != shifted:
                    shifted = None
            if shifted not in offsets:
                since = None
                shifted = None
        if row.visible:
            months.setdefault(day.replace(day=1), []).append(day)
        if row.vote is not None:
            last_vote = row.vote
        if row.lead is not None:
            recent.append((day, row.lead))
            if len(recent) == 3 and all(
                abs(value) < 0.5 and observations[d].vote in (None, 0) for d, value in recent
            ):
                # Incomplete days cast no vote but belong to the same recovery interval.
                while suspect and next(reversed(suspect)) >= recent[0][0]:
                    earlier, _ = suspect.popitem()
                    released[earlier] = day
                since = shifted = None
                recovered = day
        if (
            shifted is None
            or anchor is None
            or last_vote != shifted
            or row.dark
            or len(recent) < 3
            or abs(median(value for _, value in recent) - shifted) >= 0.5
        ):
            since = None
            continue
        if row.provisional and not row.settled:
            support[anchor] = tuple(months[anchor])
            suspect[day] = shifted
            since = since or day
    return Decision(suspect, support, since, released)
