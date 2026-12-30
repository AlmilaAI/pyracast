from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import groupby

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import every_false_zeros, select_incidents
from pyracast.incidents.models import IncidentKind
from pyracast.incidents.stop_readings import meters_only_panels
from pyracast.market_rules.register import Entry, history, on_day, timeline
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.metering.meter_periods import MeterIdentity, meter_identity_at
from pyracast.metering.models import EpiasConnectionRevision, EpiasSourceKind
from pyracast.plants.capacity import Row, capacity_rows, in_force, latest_capacity
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.intervals import merge_spans, overlaps_any
from pyracast.plants.measurements import (
    Measurement,
    MeterEvidence,
    PairedReadings,
    meter_configuration_snapshot,
    select_configuration_meter,
)
from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantRegime,
    ProductionObservation,
)
from pyracast.plants.regime import RegimeRow, paid_market_price, regime_rows
from pyracast.solar import sun_degrees

from .clock_evidence import Sun, clock_mask
from .price_stop_rule import Bounds, Pay, Reading
from .price_support import Support, match_support

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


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
    hours: tuple[Price, ...]
    bounds: Bounds | None


def _bounds(lines: dict[str, list[Entry]], day: date) -> Bounds | None:
    rates = on_day(lines, day)
    low, high = "market.priceFloor", "market.priceCeiling"
    if not all(k in rates and rates[k].decision.is_final for k in (low, high)):
        return None
    a, b = rates[low].values[low], rates[high].values[high]
    return (a, b) if isinstance(a, Decimal) and isinstance(b, Decimal) and a < b else None


def prices(first: date, last: date, as_of: datetime) -> dict[date, Prices]:
    lines = timeline([e for e in history() if e.decision.recorded_at <= as_of])
    rows = (
        MarketPrice.objects.filter(
            series=PriceSeries.DAY_AHEAD,
            starts_at__gte=midnight(first),
            starts_at__lt=midnight(last + DAY),
            first_seen_at__lte=as_of,
        )
        .order_by("starts_at", "-publication")
        .distinct("starts_at")
        .values_list("starts_at", "price", "publication", "first_seen_at")
    )
    result = {}
    for day, group in groupby(rows.iterator(), lambda r: r[0].astimezone(TIMEZONE).date()):
        hours = tuple(Price(*r) for r in group)
        start = midnight(day)
        bounds = _bounds(lines, day)
        if len(hours) == 24 and all(
            p.start == start + i * HOUR
            and p.value.is_finite()
            and p.value >= 0
            and (bounds is None or bounds[0] <= p.value <= bounds[1])
            for i, p in enumerate(hours)
        ):
            result[day] = Prices(hours, bounds)
    return result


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


def _payment(rows: Sequence[RegimeRow], spells: tuple[Support, ...] | None, day: date) -> Payment:
    row = in_force(rows, day)
    market = paid_market_price(rows, day)
    firm = (
        Pay.MISSING
        if row is None
        else {True: Pay.MARKET, False: Pay.PROTECTED, None: Pay.UNKNOWN}[market]
    )
    public = next((s for s in spells or () if s.start <= day < s.until), None)
    pay = firm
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
    )


def payments(
    rows: Sequence[RegimeRow], spells: tuple[Support, ...] | None, first: date
) -> tuple[Payment, ...]:
    boundaries = {r.first_day for r in rows}
    boundaries.update(
        r.scheme_ends_on + DAY for r in rows if r.scheme_ends_on and r.scheme_ends_on < date.max
    )
    boundaries.update(d for s in spells or () for d in (s.start, s.until))
    result = []
    previous = None
    since = first
    dates = sorted({first, *(d for d in boundaries if d > first)})
    for i, day in enumerate(dates):
        point = _payment(rows, spells, day)
        public = point.public
        key = (
            point.pay,
            point.firm,
            point.scheme,
            public.pay if public else None,
        )
        if key != previous:
            since, previous = day, key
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


@dataclass(frozen=True)
class Inputs:
    meter: Meter
    configurations: Sequence[PlantConfiguration]
    watermark: int | None
    capacity: PlantCapacity | None
    rows: tuple[Row, ...]
    terms: tuple[Payment, ...]

    def ac(self, day: date) -> float | None:
        row = in_force(self.rows, day)
        return row.inverter_capacity_mw if row and meters_only_panels(row) else None

    def sun(self, start: datetime) -> float:
        site = self.configurations[-1]
        return sun_degrees(site.latitude, site.longitude, start + HOUR / 2)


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
        raise ValueError("An Istanbul configuration is required at the cutoff")
    cfg = configurations[-1]
    if (
        cfg.region_id != plant.region_id
        or not Plant.objects.filter(
            pk=plant.pk,
            region_id=cfg.region_id,
            region__latitude=cfg.latitude,
            region__longitude=cfg.longitude,
            region__timezone=cfg.timezone,
        ).exists()
    ):
        raise ValueError("Stale plant location")
    first = len(configurations) - 1
    while first and _same_meter(configurations[first - 1], cfg):
        first -= 1
    since = midnight(cfg.production_start)
    if first:
        since = max(since, configurations[first].created_at)
    identity = meter_identity_at(
        plant.pk, effective_at=as_of, known_at=as_of, evidence_id_cutoff=watermark
    )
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
    )


def _reliable_hours(
    measured: Sequence[Measurement], paired: PairedReadings, data: Inputs, as_of: datetime
) -> Iterator[Measurement]:
    # A later clock recovery can retract earlier exclusions. Judge each provisional
    # date on its own prefix so adding another delivery cannot change the first.
    site = data.configurations[-1]
    light: Sun = {}
    for day, rows in groupby(measured, lambda r: r.starts_at.astimezone(TIMEZONE).date()):
        mask = None
        checked = False
        for row in rows:
            if row.snapshot and row.source == EpiasSourceKind.REALTIME_GENERATION:
                if not checked:
                    mask = clock_mask(
                        paired, data.rows, site.latitude, site.longitude, day, as_of, light
                    )
                    checked = True
                if mask and mask.excludes(row):
                    continue
            yield row


def readings(
    data: Inputs, ptf: dict[date, Prices], through: date, as_of: datetime
) -> Iterator[Reading]:
    start, end = data.meter.since, midnight(through + DAY)
    if not data.rows or end <= start:
        return
    config = data.configurations[-1]
    plant_id = config.plant_id
    physical = tuple(
        r
        for r in for_meter(select_incidents(plant_id, start, end, as_of), data.meter.basis)
        if r.kind != IncidentKind.PRICE
    )
    ids = frozenset(c.pk for c in data.configurations)
    paired = PairedReadings(ids)
    measured, _ = select_configuration_meter(
        data.configurations,
        start,
        end,
        as_of,
        evidence_id_cutoff=data.watermark,
        evidence=MeterEvidence(paired=paired),
        capacity=data.capacity,
        incident_revision_ids=[r.revision_id for r in physical],
    )
    # Manual precedence normally spans code runs. Learning must not borrow those entries.
    stale = set(
        ProductionObservation.objects.filter(
            plant_id=plant_id, starts_at__lt=end, ends_at__gt=start, created_at__lte=as_of
        )
        .exclude(configuration_id__in=ids)
        .values_list("pk", flat=True)
    )
    blocked = merge_spans((r.starts_at, r.ends_at or end) for r in physical)
    valid = [
        r
        for r in _reliable_hours(measured, paired, data, as_of)
        if r.ends_at <= as_of
        and r.source != "multiple_manual"
        and r.pk not in stale
        and stale.isdisjoint(r.observation_ids)
        and (r.source, r.starts_at.astimezone(TIMEZONE).date()) not in paired.invalid
        and not overlaps_any(blocked, r.starts_at, r.ends_at)
    ]
    false = false_zero_spans(
        every_false_zeros(plant_id, as_of),
        data.rows,
        config.timezone,
        {r.starts_at: r.energy_mwh for r in valid},
    )
    for row in valid:
        local = row.starts_at.astimezone(TIMEZONE)
        day = local.date()
        ac = data.ac(day)
        if ac is None or overlaps_any(false, row.starts_at, row.ends_at):
            continue
        price = ptf[day].hours[local.hour].value if day in ptf else None
        sun = data.sun(local) if price is not None and price <= 300 else 0.0
        yield Reading(day, local.hour, price, row.energy_mwh, ac, sun)
