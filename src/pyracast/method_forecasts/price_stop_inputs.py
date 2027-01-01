from collections.abc import Collection, Iterator, Mapping, Sequence
from copy import copy
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cached_property
from itertools import groupby

from django.db.models import F, Min
from django.db.models.functions import TruncDate

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import every_false_zeros, producing_line, select_incidents
from pyracast.incidents.models import IncidentKind, PriceStopSetting
from pyracast.market_rules.grid_fees import GridFees, grid_fees
from pyracast.market_rules.register import Entry, history
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.metering.meter_periods import MeterIdentity, meter_identity_at
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    in_force,
    latest_capacity,
    meters_only_panels,
)
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.intervals import merge_spans, overlaps_any
from pyracast.plants.measurements import (
    Measurement,
    MeterEvidence,
    PairedReadings,
    meter_configuration_snapshot,
    select_configuration_meter,
    select_configuration_provider_hours,
)
from pyracast.plants.models import (
    GridLevel,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantRegime,
)
from pyracast.plants.observations import select_manual_observations
from pyracast.plants.plan_source import MarketGate, gate_window, plan_submission_deadline
from pyracast.plants.regime import RegimeRow, paid_market_price, regime_rows
from pyracast.plants.standing import rated_power_mw
from pyracast.regions.models import LocationChangeStatus, RegionLocationChangeRequest
from pyracast.solar import sun_degrees

from .clock_evidence import ClockMask, Sun, clock_mask
from .price_stop_rule import STARTS_ON, Auto, Limit, Mode, Off, Pay, Reading, highest_limit
from .price_support import Support, match_support

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


class StaleSiteError(ValueError):
    """The plant's configuration does not describe where it stands at the cutoff."""


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, TIMEZONE)


@dataclass(frozen=True, slots=True)
class Price:
    start: datetime
    value: Decimal
    publication: int
    first_seen_at: datetime


@dataclass(frozen=True, slots=True)
class Prices:
    """Of one day: none unless all of its hours have one."""

    hours: tuple[Price, ...] = ()


def prices(first: date, deliveries: set[date], as_of: datetime) -> dict[date, Prices]:
    rows = (
        MarketPrice.objects.filter(
            series=PriceSeries.DAY_AHEAD,
            starts_at__gte=midnight(first),
            starts_at__lt=midnight(max(deliveries) + DAY),
            first_seen_at__lte=as_of,
        )
        .order_by("starts_at", "-publication")
        .distinct("starts_at")
        .values_list("starts_at", "price", "publication", "first_seen_at")
    )
    result = dict.fromkeys(deliveries, Prices())
    for day, group in groupby(rows.iterator(), lambda r: r[0].astimezone(TIMEZONE).date()):
        hours = tuple(Price(*r) for r in group)
        start = midnight(day)
        if len(hours) == 24 and all(
            p.start == start + i * HOUR and p.value.is_finite() and p.value >= 0
            for i, p in enumerate(hours)
        ):
            result[day] = Prices(hours)
    return result


def learning_cap(fees: GridFees) -> Decimal:
    return highest_limit(fees.get(GridLevel.TRANSMISSION))


class Register:
    """The market rules on record at a moment, read once and only when they are asked for."""

    def __init__(
        self, as_of: datetime, untold: Collection[date] = (), *, sale: bool = False
    ) -> None:
        self._sale = sale
        self._as_of = as_of
        self._untold = untold
        self._fees: dict[date, GridFees] = {}

    @cached_property
    def entries(self) -> list[Entry]:
        return [entry for entry in history() if entry.decision.recorded_at <= self._as_of]

    def known_for(self, day: date) -> list[Entry]:
        if day < STARTS_ON:
            return self.entries
        cutoff = (
            gate_window(MarketGate.SALE, day).deadline - datetime.resolution
            if self._sale and day not in self._untold
            else midnight(day)
        )
        return [entry for entry in self.entries if entry.decision.recorded_at <= cutoff]

    def fees(self, day: date) -> GridFees:
        """As they stood at the sale deadline for offers or when the day began for stops.
        Before `STARTS_ON` none was on record: the `untold` days take the one in force, the others
        keep limits that knew no fee."""
        if day < STARTS_ON and not self._sale and day not in self._untold:
            return {}
        if day not in self._fees:
            self._fees[day] = grid_fees(self.known_for(day), day)
        return self._fees[day]


def prices_before_filing(ptf: Mapping[date, Prices]) -> dict[date, Prices]:
    """The prices of each day as they stood when its plan could still be filed.

    The hour at which older prices came out is not on record: all those of the days before the
    first one whose prices were stored ahead count as published in time.
    """
    watched: date | None = (
        MarketPrice.objects.filter(series=PriceSeries.DAY_AHEAD)
        .annotate(
            day=TruncDate("starts_at", tzinfo=TIMEZONE),
            seen_on=TruncDate("first_seen_at", tzinfo=TIMEZONE),
        )
        .filter(seen_on__lt=F("day"))
        .aggregate(first=Min("day"))["first"]
    )

    def in_time(day: date, known: Prices) -> Prices:
        deadline = plan_submission_deadline(day)
        if (
            watched is None
            or day < watched
            or all(price.first_seen_at < deadline for price in known.hours)
        ):
            return known
        return prices(day, {day}, deadline - datetime.resolution)[day]

    return {day: in_time(day, known) for day, known in ptf.items()}


@dataclass(frozen=True, slots=True)
class Payment:
    start: date
    effective: date
    until: date | None
    pay: Pay
    firm: Pay
    scheme: str | None
    scheme_ends_on: date | None
    public: Support | None
    grid_level: str | None
    seller: str | None


def is_market_paid(term: Payment) -> bool:
    """By the plant's own record; the public support register can only speak against it."""
    return term.firm == Pay.MARKET and term.pay in (Pay.MARKET, Pay.UNKNOWN)


def _starts_over(before: Payment, after: Payment) -> bool:
    """Whether what the plant did under the pay before says nothing under the next one."""
    # Past stops rest on histories that began anew with every scheme.
    if after.effective >= STARTS_ON and is_market_paid(before) and is_market_paid(after):
        return False
    return (before.pay, before.firm, before.scheme, before.public and before.public.pay) != (
        after.pay,
        after.firm,
        after.scheme,
        after.public and after.public.pay,
    )


def _payment(rows: Sequence[RegimeRow], spells: tuple[Support, ...] | None, day: date) -> Payment:
    row = in_force(rows, day)
    market = paid_market_price(rows, day)
    firm = (
        Pay.MISSING
        if row is None
        else {True: Pay.MARKET, False: Pay.PROTECTED, None: Pay.UNKNOWN}[market]
    )
    public = next((s for s in spells or () if s.start <= day < s.until), None)
    pay = Pay.UNKNOWN if firm == Pay.MARKET and public and public.pay == Pay.UNKNOWN else firm
    if spells is None or (spells and public is None) or (public and public.pay == Pay.BLOCKED):
        pay = Pay.BLOCKED
    if firm == Pay.PROTECTED or (public and public.pay == Pay.PROTECTED):
        pay = Pay.PROTECTED
    return Payment(
        day,
        day,
        None,
        pay,
        firm,
        row.scheme if row else None,
        row.scheme_ends_on if row else None,
        public,
        row.grid_level if row else None,
        row.seller if row else None,
    )


def payments(
    rows: Sequence[RegimeRow], spells: tuple[Support, ...] | None, first: date
) -> tuple[Payment, ...]:
    boundaries = {r.first_day for r in rows}
    boundaries.update(
        r.scheme_ends_on + DAY for r in rows if r.scheme_ends_on and r.scheme_ends_on < date.max
    )
    boundaries.update(d for s in spells or () for d in (s.start, s.until))
    result: list[Payment] = []
    dates = sorted({first, *(d for d in boundaries if d > first)})
    for i, day in enumerate(dates):
        point = _payment(rows, spells, day)
        since = day if not result or _starts_over(result[-1], point) else result[-1].start
        until = dates[i + 1] if i + 1 < len(dates) else None
        result.append(replace(point, start=since, until=until))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Meter:
    configuration_id: int
    basis: str
    eic: str
    code_run: int
    identity: MeterIdentity | None
    since: datetime
    capacity_revision: int | None
    regime_revision: int | None


@dataclass(frozen=True, slots=True)
class Choice:
    entered_at: datetime
    mode: Mode


def chosen_mode(setting: PriceStopSetting | None) -> Mode:
    if setting is None:
        return Auto()
    if not setting.automatic:
        return Off()
    return Auto() if setting.own_limit is None else Limit(setting.own_limit)


def _choices(plant_id: int) -> tuple[Choice, ...]:
    # Whatever the cutoff of the readings: each is an order for the days after it.
    rows = PriceStopSetting.objects.filter(plant_id=plant_id).order_by("pk")
    return tuple(Choice(row.changed_at, chosen_mode(row)) for row in rows)


@dataclass(frozen=True)
class Inputs:
    meter: Meter
    configurations: Sequence[PlantConfiguration]
    watermark: int | None
    capacity: PlantCapacity | None
    rows: tuple[Row, ...]
    terms: tuple[Payment, ...]
    register: Register
    # What the firm chose about the stops, the latest last.
    choices: tuple[Choice, ...]

    def choice_before(self, moment: datetime) -> Choice | None:
        return next((row for row in reversed(self.choices) if row.entered_at < moment), None)

    def ac(self, day: date) -> float | None:
        row = in_force(self.rows, day)
        return rated_power_mw(row) if row and meters_only_panels(row) else None

    def sun(self, start: datetime) -> float:
        site = self.configurations[-1]
        return sun_degrees(site.latitude, site.longitude, start + HOUR / 2)


def with_past_fees(plant: Plant, data: Inputs, days: Collection[date], as_of: datetime) -> Inputs:
    """Of the days that had passed, those without a live forecast take the fee of their time."""
    past = {day for day in days if day < STARTS_ON and midnight(day + DAY) <= as_of}
    if not past:
        return data
    # No day of `days_with_live_rounds` is missing here. The calculation must not reach its module:
    # each change of what that one imports would discard every kept past (`past_build.py`).
    live = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        configuration__measurement_basis=data.meter.basis,
        issued_at__lte=as_of,
        target_date__in=past,
    ).values_list("target_date", flat=True)
    return replace(data, register=Register(as_of, past.difference(live)))


def _same_meter(a: PlantConfiguration, b: PlantConfiguration) -> bool:
    return (
        a.region_id,
        a.latitude,
        a.longitude,
        a.timezone,
        a.measurement_basis,
        a.eic,
        a.code_run,
    ) == (b.region_id, b.latitude, b.longitude, b.timezone, b.measurement_basis, b.eic, b.code_run)


def inputs(plant: Plant, as_of: datetime) -> Inputs:
    configurations, watermark = meter_configuration_snapshot(plant, as_of)
    if not configurations or configurations[-1].timezone != str(TIMEZONE):
        raise StaleSiteError("An Istanbul configuration is required at the cutoff")
    cfg = configurations[-1]
    # Approval moves the region before a replacement plant configuration exists.
    moved = RegionLocationChangeRequest.objects.filter(
        region_id=cfg.region_id,
        status=LocationChangeStatus.APPROVED,
        reviewed_at__lte=as_of,
        base_revision__gte=cfg.region_revision,
    ).exists()
    if cfg.region_id != plant.region_id or moved:
        raise StaleSiteError("Stale plant location")
    identity = meter_identity_at(
        plant.pk, effective_at=as_of, known_at=as_of, evidence_id_cutoff=watermark
    )
    # First activation stamps the existing configuration in place. Before that opening
    # the same configuration belonged to manual run zero.
    if (
        not identity
        and cfg.code_run == 1
        and watermark is None
        and EpiasConnectionRevision.objects.filter(
            connection__plant=plant, revision=1, connected_at__gt=as_of
        ).exists()
    ):
        cfg = copy(cfg)
        cfg.code_run = 0
        cfg.eic = ""
        configurations = [*configurations[:-1], cfg]
    first = len(configurations) - 1
    while first and _same_meter(configurations[first - 1], cfg):
        first -= 1
    since = midnight(cfg.production_start)
    if first:
        since = max(since, configurations[first].created_at)
    spells: tuple[Support, ...] | None = ()
    if identity:
        revisions = {
            r.revision: r
            for r in EpiasConnectionRevision.objects.filter(
                connection_id=identity.connection_id,
                revision__in=(identity.period_start, identity.revision),
            )
        }
        if identity.period_start > 1:
            since = max(since, revisions[identity.period_start].connected_at)
        revision = revisions[identity.revision]
        verified = (revision.code_run_start, revision.provider_plant_id, revision.eic) == (
            cfg.code_run,
            identity.realtime_id,
            cfg.eic,
        )
        spells = match_support(identity.realtime_id, cfg.eic) if verified else None
    elif cfg.eic or cfg.code_run:
        spells = None
    capacity = latest_capacity(plant.pk, as_of=as_of)
    regime = (
        PlantRegime.objects.filter(plant=plant, recorded_at__lte=as_of)
        .order_by("-revision")
        .prefetch_related("rows")
        .first()
    )
    meter = Meter(
        cfg.pk,
        cfg.measurement_basis,
        cfg.eic,
        cfg.code_run,
        identity,
        since,
        capacity.revision if capacity else None,
        regime.revision if regime else None,
    )
    return Inputs(
        meter,
        configurations[first:],
        watermark,
        capacity,
        capacity_rows(capacity) if capacity else (),
        payments(regime_rows(regime) if regime else (), spells, since.astimezone(TIMEZONE).date()),
        Register(as_of),
        _choices(plant.pk),
    )


def _meter_hours(
    data: Inputs,
    start: datetime,
    end: datetime,
    as_of: datetime,
    paired: PairedReadings,
    stops: list[int],
) -> list[Measurement]:
    # The ordinary manual policy spans code changes. A prior run must neither
    # supply evidence nor hide an hour of the current provider.
    manual = select_manual_observations(
        data.configurations[-1].plant_id, data.meter.basis, as_of, start=start, end=end
    )
    stale = {
        r.pk
        for r in manual
        if r.configuration_id not in paired.configurations or r.code_run != data.meter.code_run
    }
    evidence = MeterEvidence(paired=paired)
    measured, _ = select_configuration_meter(
        data.configurations,
        start,
        end,
        as_of,
        evidence_id_cutoff=data.watermark,
        evidence=evidence,
        capacity=data.capacity,
        incident_revision_ids=stops,
        snapshot_ids=[] if stale else None,
    )
    if not stale:
        return measured
    current = merge_spans((r.starts_at, r.ends_at) for r in manual if r.pk not in stale)
    provider = select_configuration_provider_hours(
        data.configurations, start, end, as_of, evidence_id_cutoff=data.watermark, evidence=evidence
    )
    rows = [r for r in measured if r.pk not in stale and stale.isdisjoint(r.observation_ids)]
    rows.extend(r for r in provider if not overlaps_any(current, r.starts_at, r.ends_at))
    return sorted(rows, key=lambda r: r.starts_at)


def _clock_groups(
    data: Inputs, paired: PairedReadings, dates: set[date], as_of: datetime
) -> Iterator[tuple[list[date], ClockMask | None]]:
    # A recovery can retract earlier exclusions. Reuse the stream until that happens.
    site = data.configurations[-1]
    light: Sun = {}
    previous = None
    group: list[date] = []
    for day in sorted(dates):
        mask = clock_mask(paired, data.rows, site.latitude, site.longitude, day, as_of, light)
        if previous and (not mask or not previous.suspect.issubset(mask.suspect)):
            yield group, previous
            group = []
        group.append(day)
        previous = mask
    yield group, previous


def reading_groups(
    data: Inputs, ptf: dict[date, Prices], first: date, dates: set[date], as_of: datetime
) -> Iterator[tuple[list[date], Iterator[Reading]]]:
    """Of the days until which the readings count, those that the same readings serve, in order."""
    # Clock shifts and false zeros follow the meter across changes in pay.
    # Only the price fit starts over at the payment boundary.
    start, end = data.meter.since, midnight(max(dates) + DAY)
    fit_start = max(start, midnight(first))
    if not data.rows or end <= fit_start:
        return
    plant_id = data.configurations[-1].plant_id
    recorded = select_incidents(plant_id, start, end, as_of)
    physical = tuple(
        r for r in for_meter(recorded, data.meter.basis) if r.kind != IncidentKind.PRICE
    )
    paired = PairedReadings(frozenset(c.pk for c in data.configurations))
    measured = _meter_hours(
        data, start, end, as_of, paired, [r.revision_id for r in physical if r.stops_plant]
    )
    blocked = merge_spans((r.starts_at, r.ends_at or end) for r in physical)
    valid = [
        r
        for r in measured
        if r.ends_at <= as_of
        and r.source != "multiple_manual"
        and (r.source, r.starts_at.astimezone(TIMEZONE).date()) not in paired.invalid
    ]
    zeros = every_false_zeros(plant_id, as_of)
    line = producing_line(data.rows, recorded, data.configurations[-1].timezone)
    for group, mask in _clock_groups(data, paired, dates, as_of):
        reliable = [r for r in valid if not mask or not mask.excludes(r)]
        # A constrained plant can prove that production resumed without
        # supplying an unconstrained observation to the price rule.
        false = false_zero_spans(zeros, line, {r.starts_at: r.energy_mwh for r in reliable})
        usable = [
            r
            for r in reliable
            if r.starts_at >= fit_start
            and not overlaps_any(blocked, r.starts_at, r.ends_at)
            and not overlaps_any(false, r.starts_at, r.ends_at)
        ]
        yield group, readings(data, ptf, usable)


def readings(
    data: Inputs, ptf: dict[date, Prices], usable: Sequence[Measurement]
) -> Iterator[Reading]:
    for row in usable:
        local = row.starts_at.astimezone(TIMEZONE)
        day = local.date()
        ac = data.ac(day)
        if ac is None:
            continue
        price = ptf[day].hours[local.hour].value if day in ptf and ptf[day].hours else None
        cap = learning_cap(data.register.fees(day))
        sun = data.sun(local) if price is not None and price <= cap else 0.0
        yield Reading(day, local.hour, price, row.energy_mwh, ac, sun, cap)
