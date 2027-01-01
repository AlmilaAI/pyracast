"""When a plant paid by the market should stand: a business decision, not a guess at output. Below
its grid fee every MWh fed in loses money, so neither that it ran in such hours nor a smaller
forecast error is a reason to drop the zeros. Under fixed pay only the firm's own word calls."""

from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from math import isfinite

# Kept with every stop the rule expects; any change of the rule changes this name.
RULE_VERSION = "price-stops-4"
LAG = timedelta(days=2)
# TL/MWh. Up to it a plant paid by the market is expected to stand before its own hours tell,
# where no grid fee is known.
STARTING_LIMIT = Decimal(100)
# Live forecasts of the days before it knew the learned limit alone.
STARTS_ON = date(2027, 1, 1)
# First delivery for which the desk saw a priced offer. Earlier live rounds promised plain MWh.
OFFERS_FROM = date(2027, 1, 3)
# TL/MWh. The lowest cap for learning.
HIGHEST_LIMIT = Decimal(300)
RAN = "ran on last cheap date"


def highest_limit(transmission_fee: Decimal | None) -> Decimal:
    """The highest price, in TL/MWh, of the hours that teach a limit, by the fee known then."""
    return max(HIGHEST_LIMIT, Decimal("1.5") * (transmission_fee or 0))


class Basis(StrEnum):
    """What a limit rests on, as each stop keeps it."""

    LEARNED = "learned limit"
    STARTING = "starting limit"
    FEE = "grid fee"
    FIRM = "firm limit"


class Pay(StrEnum):
    MARKET = "market"
    UNKNOWN = "licensed unknown"
    PROTECTED = "protected"
    MISSING = "missing pay"
    BLOCKED = "unverified identity"


@dataclass(frozen=True, slots=True)
class Auto:
    pass


@dataclass(frozen=True, slots=True)
class Off:
    pass


@dataclass(frozen=True, slots=True)
class Limit:
    """The highest price at which the firm says that its plant stands."""

    tl_per_mwh: Decimal


type Mode = Auto | Off | Limit


@dataclass(frozen=True, slots=True)
class Reading:
    day: date
    hour: int
    price: Decimal | None
    mwh: float
    ac_mw: float
    sun: float
    # The highest price that teaches on this day.
    cap: Decimal = HIGHEST_LIMIT

    @property
    def stood(self) -> bool:
        return Decimal(str(self.mwh)) <= _fraction(self.ac_mw)


@dataclass(frozen=True, slots=True)
class Sample:
    day: date
    price: Decimal
    stopped: bool


@dataclass(frozen=True, slots=True)
class Evidence:
    through: date
    first_output: date | None
    last_output: date | None
    first_qualifying_day: date | None
    last_qualifying_day: date | None
    count: int
    stops: int
    cheap_count: int
    cheap_stops: int
    stop_dates: tuple[date, ...]
    winner: Decimal | None
    last_day: date | None
    last_count: int
    last_stops: int
    # Hours of the last day of the spell with a price up to the starting limit.
    start_count: int
    start_stops: int


def _winner(rows: list[Sample]) -> Decimal | None:
    change: Counter[Decimal] = Counter()
    for row in rows:
        change[row.price] += -1 if row.stopped else 1
    best = cost = 0
    winner = None
    for price in sorted(change):
        cost += change[price]
        if cost < best:
            best, winner = cost, price
    return winner


def _fraction(ac_mw: float) -> Decimal:
    return Decimal(str(ac_mw)) * Decimal("0.02")


class History:
    """One ordered stream of distinct Istanbul meter hours, for one meter and basis."""

    def __init__(self, rows: Iterable[Reading]) -> None:
        self._rows = iter(rows)
        self._next = next(self._rows, None)
        self._first: date | None = None
        self._latest: date | None = None
        self._cheap: deque[Sample] = deque(maxlen=30)
        # A fitted price occurs within the 200, but its last date may straddle that edge.
        self._recent: deque[Sample] = deque(maxlen=200 + 23)
        self._last_cheap: list[Sample] = []
        self._through = self._since = date.min

    def _observe(self, row: Reading) -> None:
        if not isfinite(row.mwh) or row.mwh < 0 or not isfinite(row.ac_mw) or row.ac_mw <= 0:
            return
        if self._first is None and row.mwh > 0:
            self._first = row.day
        self._latest = row.day
        if not row.sun > 10 or row.price is None or not 0 <= row.price <= row.cap:
            return
        sample = Sample(row.day, row.price, row.stood)
        # An hour that ran speaks against the starting limit from the first day on.
        if row.price <= STARTING_LIMIT:
            if self._last_cheap and self._last_cheap[-1].day != row.day:
                self._last_cheap.clear()
            self._last_cheap.append(sample)
        if self._first is None or row.day < self._first + LAG:
            return
        self._recent.append(sample)
        if row.price <= 50:
            self._cheap.append(sample)

    def through(self, day: date, since: date) -> Evidence:
        if (
            day < self._through
            or since < self._since
            or (since != self._since and since <= self._through)
        ):
            raise ValueError("History must advance in delivery order")
        if since != self._since:
            self._first = self._latest = None
            self._recent.clear()
            self._cheap.clear()
            self._last_cheap.clear()
        self._through, self._since = day, since
        while (row := self._next) is not None and row.day <= day:
            if row.day >= since:
                self._observe(row)
            self._next = next(self._rows, None)
            if self._next and (self._next.day, self._next.hour) <= (row.day, row.hour):
                raise ValueError("Expected one reading per hour in order")
        fit = list(self._recent)[-200:]
        winner = _winner(fit)
        last = [s for s in self._recent if winner is not None and s.price <= winner]
        last_day = last[-1].day if last else None
        latest = [s for s in last if s.day == last_day]
        stops = [s.day for s in self._cheap if s.stopped]
        return Evidence(
            day,
            self._first,
            self._latest,
            fit[0].day if fit else None,
            fit[-1].day if fit else None,
            len(fit),
            sum(s.stopped for s in fit),
            len(self._cheap),
            len(stops),
            tuple(dict.fromkeys(stops)),
            winner,
            last_day,
            len(latest),
            sum(s.stopped for s in latest),
            len(self._last_cheap),
            sum(s.stopped for s in self._last_cheap),
        )


@dataclass(frozen=True, slots=True)
class Decision:
    limit: Decimal | None
    reason: str


def decide(
    evidence: Evidence,
    pay: Pay,
    mode: Mode,
    *,
    starts: bool = False,
    fee: Decimal | None = None,
    cap: Decimal = HIGHEST_LIMIT,
) -> Decision:
    """The firm's own limit before all others. Else the learned one, at most the day's `cap`. For a
    plant that `starts` at least the grid fee, whatever it did; where none is known and nothing is
    learned, the starting limit unless it ran on its last day with such a price."""
    if isinstance(mode, Off):
        return Decision(None, "off")
    # Business rule: only the firm can know this price, whatever its pay, so its word needs no
    # proof by the meter and also counts below the grid fee.
    if isinstance(mode, Limit):
        return Decision(mode.tl_per_mwh, Basis.FIRM)
    if not isinstance(mode, Auto):
        raise ValueError("Unknown price mode")
    learned = _learned(evidence, pay, cap)
    if not starts:
        return learned
    if fee is not None and (learned.limit is None or learned.limit < fee):
        return Decision(fee, Basis.FEE)
    if learned.limit is not None:
        return learned
    if 2 * evidence.start_stops < evidence.start_count:
        return Decision(None, RAN)
    return Decision(STARTING_LIMIT, Basis.STARTING)


def _learned(evidence: Evidence, pay: Pay, cap: Decimal) -> Decision:
    if pay not in (Pay.MARKET, Pay.UNKNOWN):
        return Decision(None, pay.value)
    if evidence.last_output is None:
        return Decision(None, "no own output in spell")
    if pay == Pay.UNKNOWN and evidence.cheap_count < 15:
        return Decision(None, "fewer than 15 cheap hours")
    if len(evidence.stop_dates) < 2:
        return Decision(None, "fewer than two stop dates")
    if 10 * evidence.cheap_stops < 9 * evidence.cheap_count:
        return Decision(None, "below 90% stopped")
    if evidence.winner is None:
        return Decision(None, "no improvement over running")
    if 2 * evidence.last_stops < evidence.last_count:
        return Decision(None, RAN)
    return Decision(min(evidence.winner, cap), Basis.LEARNED)


def is_called(
    price: Decimal, sun: float, mode: Mode, decision: Decision, *, daylight: bool = False
) -> bool:
    """Whether the plant is expected to stand in an hour with this price and mid-hour sun."""
    if decision.limit is None or price > decision.limit:
        return False
    # At the fee itself running costs nothing.
    if price == decision.limit and decision.reason == Basis.FEE:
        return False
    return daylight if isinstance(mode, Limit) else sun > 10
