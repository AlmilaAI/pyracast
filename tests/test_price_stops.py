from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.register import Entry, record, revision
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.method_forecasts.price_stop_rule import Interval, Limit, Off
from pyracast.method_forecasts.price_stops import Delivery, price_stop_forecasts
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.plants.regime import InitialRegime
from tests.support.domain import System, make_system
from tests.support.metering import connect
from tests.support.production_history import upload
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MONDAY = datetime(2026, 12, 14, tzinfo=TIMEZONE)
ARRIVAL = datetime(2026, 12, 22, 13, 8, tzinfo=TIMEZONE)


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: MONDAY - 10 * DAY)
    decision = MarketDecision(
        first_day=date(2026, 1, 1),
        is_final=True,
        read_on=MONDAY.date(),
        recorded_at=MONDAY - 20 * DAY,
        title="Price bounds",
    )
    assert record(
        Entry(decision, {"market.priceFloor": Decimal(0), "market.priceCeiling": Decimal(4500)}),
        revision(),
    )


def site(label: str, scheme: str = "market") -> tuple[System, Plant]:
    system = make_system(approved=True, label=label)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Site", production_start=date(2026, 10, 1)),
        Values(8, 12, inverter_capacity_mw=10),
        regime=InitialRegime("licensed", "self", scheme=scheme),
    )
    connect(plant, system.admin)
    plant.refresh_from_db()
    return system, plant


def delivery(plant: Plant, offset: int, quarters: bool = False) -> Delivery:
    assert plant.current_configuration_id
    return Delivery(
        (MONDAY + offset * DAY).date(),
        plant.pk,
        plant.current_configuration_id,
        42,
        None,
        (Interval(0.25),) * 96 if quarters else (Interval(1),) * 24,
    )


def meter(offset: int, value: str = "0", hour: int = 12) -> ObservationInput:
    start = MONDAY + offset * DAY + hour * HOUR
    return ObservationInput(start, start + HOUR, Decimal(value))


def prices(offset: int, seen: datetime, publication: int = 1, **values: str) -> None:
    entries = (
        {int(k): v for k, v in values.items()}
        if values
        else {h: "0" if h == 12 else "500" for h in range(24)}
    )
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=MONDAY + offset * DAY + h * HOUR,
            publication=publication,
            price=Decimal(v),
            first_seen_at=seen,
        )
        for h, v in entries.items()
    )


def test_same_eic_two_workspaces_and_repeatable_corrections(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = site("first")
    other, second = site("second")
    now = MONDAY + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0, "0.2"), meter(1), meter(2, "1")])
    upload(other, second, [meter(-2, "1"), meter(0, "1"), meter(1, "1")])
    for i in range(6):
        prices(i, now)
    days = [delivery(plant, n) for n in (2, 3, 4)]

    def correct() -> None:
        try:
            prices(3, now, 2, **{"12": "500"})
        finally:
            connections.close_all()

    with read_snapshot():
        with CaptureQueriesContext(connection) as queries:
            wed, thu, fri = price_stop_forecasts(plant, days, as_of=now)
        assert not wed.changes
        assert not fri.changes
        assert thu.effective[12].mwh == 0
        assert thu.original[12].mwh == 1
        assert thu.evidence.cheap_count == 2
        assert fri.evidence.last_stops == 0
        with ThreadPoolExecutor(1) as pool:
            pool.submit(correct).result(timeout=10)
        with CaptureQueriesContext(connection) as one:
            assert price_stop_forecasts(plant, [days[1]], as_of=now) == (thu,)
        assert len(queries) == len(one)
    with read_snapshot():
        assert not price_stop_forecasts(plant, [days[1]], as_of=now)[0].changes
        assert not price_stop_forecasts(second, [delivery(second, 4)], as_of=now)[0].changes
        with pytest.raises(ValueError, match="scoped plant"):
            price_stop_forecasts(second, days, as_of=now)


def test_late_prices_and_sparse_revisions_preserve_quarters(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = site("office")
    filing = MONDAY + 5 * DAY + timedelta(hours=15, minutes=30)
    monkeypatch.setattr(timezone, "now", lambda: filing)
    upload(owner, plant, [meter(0, "1")])
    day = delivery(plant, 6, True)
    limit = Limit(Decimal("170.01"))

    def preview(now: datetime) -> tuple[int, ...]:
        with read_snapshot():
            (result,) = price_stop_forecasts(plant, [day], as_of=now, mode=limit)
        assert result.original == day.intervals
        assert result.total_mwh == 24 - len(result.changes)
        return tuple(c.hour for c in result.changes)

    prices(
        6,
        ARRIVAL,
        1,
        **{str(h): {10: "174.99", 11: "170.01", 12: "0"}.get(h, "500") for h in range(24)},
    )
    assert preview(filing) == ()
    assert preview(ARRIVAL) == (11, 12)
    prices(6, ARRIVAL + HOUR, 2, **{"11": "170.02"})
    assert preview(ARRIVAL + HOUR) == (12,)
    prices(6, ARRIVAL + 2 * HOUR, 3, **{"11": "170.01"})
    assert preview(ARRIVAL + 2 * HOUR) == (11, 12)
    assert preview(ARRIVAL) == (11, 12)
    with read_snapshot():
        (result,) = price_stop_forecasts(plant, [day], as_of=ARRIVAL, mode=Limit(Decimal(0)))
        assert result.effective[48:52] == (Interval(0),) * 4
        assert not price_stop_forecasts(plant, [day], as_of=ARRIVAL, mode=Off())[0].changes
        incomplete = replace(
            day, intervals=(*day.intervals[:48], Interval(None, False), *day.intervals[49:])
        )
        (missing,) = price_stop_forecasts(plant, [incomplete], as_of=ARRIVAL, mode=limit)
        assert missing.total_mwh is None
        assert missing.effective[49].mwh == 0.25


def test_price_incident_needs_meter_and_does_not_hide_correction_or_physical_loss(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.operations import save_incident

    owner, plant = site("loss")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1)])
    for i in range(5):
        prices(i, now)

    def loss(kind: str) -> None:
        save_incident(
            Member(owner.member),
            owner.tenant.pk,
            owner.region.pk,
            plant.pk,
            kind=kind,
            title="Stop",
            notes="",
            starts_at=meter(1).starts_at,
            ends_at=meter(1).ends_at,
            effect="plant_stopped" if kind == "price" else "grid_limit",
            grid_limit_mw=None if kind == "price" else 1.0,
            stations_out=[],
            available_dc_mw=None,
        )

    def check(at: datetime) -> tuple[int, int]:
        (result,) = price_stop_forecasts(plant, [delivery(plant, 3)], as_of=at)
        return result.evidence.cheap_count, len(result.changes)

    loss("price")
    assert check(now) == (2, 1)
    monkeypatch.setattr(timezone, "now", lambda: now + HOUR)
    upload(owner, plant, [meter(1, "1")])
    assert check(now + HOUR) == (2, 0)
    monkeypatch.setattr(timezone, "now", lambda: now + 2 * HOUR)
    loss("grid")
    assert check(now + 2 * HOUR) == (1, 0)
    assert check(now) == (2, 1)


def test_empty_fixed_spell_resets_history_and_late_payment_revision_is_pinned(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.models import RegimeOrigin
    from pyracast.plants.regime import RegimeRow, record_regime

    owner, plant = site("terms")
    now = MONDAY + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1)])
    for i in range(6):
        prices(i, now)
    base = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="market")
    start = MONDAY.date() + 2 * DAY
    fixed = replace(base, entry=2, first_day=start, scheme="yekdem", scheme_ends_on=start + DAY)
    record_regime(
        plant,
        [base, fixed],
        actor=owner.member,
        revision=2,
        recorded_at=now + HOUR,
        origin=RegimeOrigin.WORKSPACE,
    )
    days = [delivery(plant, i) for i in (3, 4, 5)]
    assert price_stop_forecasts(plant, days, as_of=now)[0].changes
    last, after, later = price_stop_forecasts(plant, days, as_of=now + HOUR, mode=Limit(Decimal(0)))
    assert last.payment.pay == "protected"
    assert not last.changes
    assert after.payment.start == start + 2 * DAY
    assert after.evidence.cheap_count == 0
    assert not later.changes


def test_stored_full_stops_and_unknown_loss_preserve_original(series_reads: SeriesReads) -> None:
    from pyracast.method_forecasts.price_stop_delivery import stored_delivery
    from pyracast.plants.incident_forecasts import known_outages
    from tests.support.domain import NOW
    from tests.support.incidents import incident

    read = series_reads
    issue = read.issue(0, power_mw=8)
    issue.refresh_from_db()
    start = datetime.combine(issue.target_date, datetime.min.time(), TIMEZONE)
    incident(read.system, read.plant, start + 11 * HOUR, start + 12 * HOUR)
    incident(read.system, read.plant, start + 12 * HOUR, start + 13 * HOUR, effect="unknown")
    with read_snapshot():
        known = known_outages(read.plant.pk, start, start + DAY, NOW)
        for resolution in [60, 15]:
            d = stored_delivery(
                read.plant, issue, None, known, as_of=NOW, resolution_minutes=resolution
            )
            n = len(d.intervals) // 24
            assert all(r.mwh == 0 for r in d.intervals[11 * n : 12 * n])
            assert "unknown_outage_impact" in d.intervals[12 * n].flags
            assert d.intervals[12 * n].mwh == 8 / n
    assert issue.payloads is not None
    assert issue.payloads["60"]["intervals"][11]["energy_mwh"] == 8
    with pytest.raises(ValueError, match="unavailable"):
        stored_delivery(
            read.plant, issue, None, known, as_of=issue.issued_at - HOUR, resolution_minutes=60
        )
    issue.payloads["60"]["intervals"][0]["start"] = start.replace(minute=5).isoformat()
    with pytest.raises(ValueError, match="tile"):
        stored_delivery(
            read.plant, issue, None, replace(known, stops=()), as_of=NOW, resolution_minutes=60
        )


def test_incomplete_expensive_correction_and_retry_are_not_cheap_history(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = site("sparse")
    now = MONDAY + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1)])
    prices(0, now)
    prices(1, now, 1, **{"12": "0"})
    prices(3, now)
    days = [delivery(plant, 3)]

    def check(step: int) -> tuple[int, int]:
        (preview,) = price_stop_forecasts(plant, days, as_of=now + step * HOUR)
        return preview.evidence.cheap_count, len(preview.changes)

    assert check(0) == (1, 0)
    prices(1, now + HOUR, 2, **{str(i): "500" for i in range(24) if i != 12})
    assert check(1) == (2, 1)
    (missing,) = price_stop_forecasts(plant, [delivery(plant, 4)], as_of=now + HOUR)
    assert missing.decision.reason == "no complete final price day"
    prices(1, now + 2 * HOUR, 3, **{"12": "0"})
    assert check(2) == (2, 1)
    prices(1, now + 3 * HOUR, 4, **{"12": "400"})
    assert check(3) == (1, 0)
    with pytest.raises(ValueError, match="Stale forecast"):
        price_stop_forecasts(plant, [replace(days[0], configuration_id=-1)], as_of=now)
    assert price_stop_forecasts(plant, [], as_of=now) == ()
    with pytest.raises(ValueError, match="nonnegative"):
        replace(days[0], intervals=())
    with pytest.raises(ValueError, match="Istanbul"):
        price_stop_forecasts(plant, days, as_of=MONDAY - 20 * DAY)
    with pytest.raises(ValueError, match="read snapshot"), transaction.atomic():
        price_stop_forecasts(plant, days, as_of=now)


def test_meter_change_disconnect_and_public_conflict(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.operations import activate_configuration
    from tests.support.meter_periods import Meter, attach, detach

    owner, plant = site("period")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(0, "1")])
    prices(6, now)
    day = delivery(plant, 6)
    mode = Limit(Decimal(0))
    assert price_stop_forecasts(plant, [day], as_of=now, mode=mode)[0].changes
    activate_configuration(
        owner.member, plant, owner.region, PlantParameters("Site", date(2026, 10, 2))
    )
    assert price_stop_forecasts(plant, [day], as_of=now, mode=mode)[0].changes
    detach(monkeypatch, plant, owner.admin, now + HOUR)
    (blocked,) = price_stop_forecasts(plant, [day], as_of=now + HOUR, mode=mode)
    assert blocked.payment.pay == "unverified identity"
    assert not blocked.changes
    attach(monkeypatch, plant, owner.admin, now + 2 * HOUR, Meter(3208, code="40W000005014943Y"))
    plant.refresh_from_db()
    new = delivery(plant, 6)
    (protected,) = price_stop_forecasts(plant, [new], as_of=now + 2 * HOUR, mode=mode)
    assert protected.payment.pay == "protected"
    assert not protected.changes
    with pytest.raises(ValueError, match="Stale forecast"):
        price_stop_forecasts(plant, [day], as_of=now + 2 * HOUR)
    assert price_stop_forecasts(plant, [day], as_of=now, mode=mode)[0].changes


def test_missing_ac_and_stale_location(market: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants.capacity import plant_capacity
    from tests.support.plant_operations import replace_capacity_rows

    owner, plant = site("inverter")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(0, "1"), meter(1)])
    (first,) = plant_capacity(plant)[1]
    replace_capacity_rows(
        plant,
        (first, replace(first, entry=2, first_day=MONDAY.date() + DAY, inverter_capacity_mw=None)),
    )
    prices(5, now)
    day = delivery(plant, 5)
    (preview,) = price_stop_forecasts(plant, [day], as_of=now, mode=Limit(Decimal(0)))
    assert preview.decision.reason == "no panel-only inverter capacity"
    assert preview.evidence.last_output == MONDAY.date()
    plant.region_id += 1
    with pytest.raises(ValueError, match="Stale plant location"):
        price_stop_forecasts(plant, [day], as_of=now)


@pytest.mark.parametrize("whole", [False, True])
def test_historical_loss_uses_capacity_at_cutoff(series_reads: SeriesReads, whole: bool) -> None:
    from pyracast.incidents.operations import save_incident
    from pyracast.method_forecasts.part_out import DayWithoutLosses
    from pyracast.method_forecasts.price_stop_delivery import stored_delivery
    from pyracast.plants.capacity import plant_capacity, record_capacity
    from pyracast.plants.incident_forecasts import known_outages
    from pyracast.plants.models import CapacityOrigin
    from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
    from tests.support.domain import NOW

    read = series_reads
    stages: dict[str, object] = {
        "whole_plant": DayWithoutLosses(
            WholePlantDay(76, tuple(WholeHour(8, ()) for _ in range(24))), (), 0.0
        ).as_dict()
    }
    issue = read.issue(0, power_mw=8, stages=stages if whole else None)
    issue.refresh_from_db()
    start = datetime.combine(issue.target_date, datetime.min.time(), TIMEZONE)
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Grid restriction",
        notes="",
        starts_at=start + 11 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="grid_limit",
        grid_limit_mw=1,
        stations_out=[],
        available_dc_mw=None,
    )
    with read_snapshot():
        known = known_outages(read.plant.pk, start, start + DAY, NOW)
        d = stored_delivery(read.plant, issue, None, known, as_of=NOW, resolution_minutes=60)
    if not whole:
        assert d.intervals[11].mwh is None
        assert "outage_update_pending" in d.intervals[11].flags
        return
    assert d.intervals[11].mwh == pytest.approx(1)
    revision, rows = plant_capacity(read.plant)
    record_capacity(
        read.plant,
        tuple(replace(row, export_limit_mw=70) for row in rows),
        actor=read.system.member,
        origin=CapacityOrigin.SYSTEM,
        revision=revision + 1,
        recorded_at=NOW + HOUR,
    )
    with read_snapshot():
        assert (
            stored_delivery(read.plant, issue, None, known, as_of=NOW, resolution_minutes=60) == d
        )
        later = stored_delivery(
            read.plant, issue, None, known, as_of=NOW + HOUR, resolution_minutes=60
        )
        assert later.intervals[11].mwh is None


def test_manual_output_and_unpriced_day_do_not_substitute_for_final_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True, label="manual")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters("Site", MONDAY.date()),
        Values(8, 12, inverter_capacity_mw=10),
        regime=InitialRegime("licensed", "self", scheme="market"),
    )
    upload(system, plant, [meter(0, "1")])
    prices(5, now)
    start = delivery(plant, 0)
    day = delivery(plant, 5)
    mode = Limit(Decimal(0))
    (missing,) = price_stop_forecasts(plant, [start], as_of=now, mode=mode)
    assert not missing.evidence.last_output
    ended = MarketDecision(
        first_day=now.date(),
        is_final=True,
        read_on=now.date(),
        recorded_at=now,
        title="End price bounds",
    )
    assert record(Entry(ended, {"market.priceCeiling": None}), revision())
    (invalid,) = price_stop_forecasts(plant, [day], as_of=now, mode=mode)
    assert invalid.decision.reason == "invalid firm limit"
    assert len(invalid.prices.hours) == 24
    MarketPrice.objects.create(
        series=PriceSeries.DAY_AHEAD,
        starts_at=now + timedelta(minutes=1),
        price=Decimal(1),
        first_seen_at=now,
        publication=2,
    )
    (malformed,) = price_stop_forecasts(plant, [day], as_of=now, mode=mode)
    assert not malformed.prices.hours


def market_from(owner: System, plant: Plant, start: date, now: datetime) -> None:
    from pyracast.plants.models import RegimeOrigin
    from pyracast.plants.regime import RegimeRow, record_regime

    before = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="other")
    record_regime(
        plant,
        [before, replace(before, entry=2, first_day=start, scheme="market")],
        actor=owner.member,
        revision=2,
        recorded_at=now,
        origin=RegimeOrigin.WORKSPACE,
    )


@pytest.mark.parametrize(("shifted", "recover"), [(True, False), (False, False), (True, True)])
def test_provisional_stops_train_the_limit_only_with_a_reliable_clock(
    market: None, monkeypatch: pytest.MonkeyPatch, shifted: bool, recover: bool
) -> None:
    from tests.support.meter_periods import Meter, attach
    from tests.support.provisional_measurements import acquisition

    monkeypatch.setattr(timezone, "now", lambda: MONDAY - 30 * DAY)
    owner = make_system(approved=True, label="shift")
    plant = create_plant(
        Member(owner.member),
        owner.tenant.pk,
        owner.region.pk,
        PlantParameters("Site", date(2026, 10, 1)),
        Values(
            8, 12, inverter_capacity_mw=10, storage_present=False, other_generation_present=False
        ),
        regime=InitialRegime("licensed", "self", scheme="market"),
    )
    link = attach(monkeypatch, plant, owner.admin, MONDAY - 30 * DAY, Meter(2, 77))
    plant.refresh_from_db()
    assert plant.current_configuration
    source = plant.current_configuration, link
    settled: list[str | None] = ["0"] * 9
    settled.extend(["1", "3", "5", "7", "7", "5", "3", "1"])
    settled.extend(["0"] * 7)
    early = [*settled[1:], "0"]
    for offset in range(-20, -13):
        day = MONDAY.date() + offset * DAY
        acquisition(source, day=day, values=early if shifted else settled)
        acquisition(source, "settlement_injection", day=day, values=settled)
    now = MONDAY + 5 * DAY
    if recover:
        for i in range(5):
            prices(i, now)
            if i < 3:
                acquisition(source, day=MONDAY.date() + i * DAY, values=settled)
        first, last = delivery(plant, 2), delivery(plant, 4)
        early_day, recovered = price_stop_forecasts(plant, [first, last], as_of=now)
        assert early_day.evidence.cheap_count == 0
        assert recovered.evidence.cheap_count == 3
        assert price_stop_forecasts(plant, [first], as_of=now) == (early_day,)
        return
    for i in (0, 1):
        prices(i, now)
        acquisition(source, day=MONDAY.date() + i * DAY, values=["0"] * 24)
    prices(3, now)
    (preview,) = price_stop_forecasts(plant, [delivery(plant, 3)], as_of=now)
    assert preview.evidence.first_output == MONDAY.date() - 20 * DAY
    assert preview.evidence.cheap_count == (0 if shifted else 2)
    assert bool(preview.changes) is not shifted

    market_from(owner, plant, date(2026, 12, 1), now)
    acquisition(source, day=MONDAY.date() - 2 * DAY, values=early if shifted else settled)
    november, december = delivery(plant, -14), delivery(plant, 3)
    with read_snapshot():
        with CaptureQueriesContext(connection) as single:
            (alone,) = price_stop_forecasts(plant, [december], as_of=now)
        with CaptureQueriesContext(connection) as batch:
            prior, together = price_stop_forecasts(plant, [november, december], as_of=now)
        assert len(single) == len(batch)
        assert alone == together
        assert price_stop_forecasts(plant, [december, november], as_of=now) == (alone, prior)
    assert alone.evidence.first_output == (None if shifted else MONDAY.date() - 2 * DAY)
    assert alone.evidence.cheap_count == (0 if shifted else 2)
    assert alone.effective[12].mwh == (1 if shifted else 0)


def test_first_connection_separates_manual_history_and_restores_provider(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.meter_periods import Meter, attach
    from tests.support.provisional_measurements import acquisition

    owner = make_system(approved=True, label="first-run")
    plant = create_plant(
        Member(owner.member),
        owner.tenant.pk,
        owner.region.pk,
        PlantParameters("Site", date(2026, 10, 1)),
        Values(8, 12, inverter_capacity_mw=10),
        regime=InitialRegime("licensed", "self", scheme="market"),
    )
    before = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: before)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1)])
    for offset in (0, 1, 3):
        prices(offset, before)
    day = delivery(plant, 3)
    (manual,) = price_stop_forecasts(plant, [day], as_of=before)
    assert manual.changes
    link = attach(monkeypatch, plant, owner.admin, before + HOUR, Meter(2, 77))
    plant.refresh_from_db()
    assert plant.current_configuration
    assert plant.current_configuration.pk == day.configuration_id
    (empty,) = price_stop_forecasts(plant, [day], as_of=before + HOUR)
    assert empty.evidence.last_output is None
    assert not empty.changes
    assert price_stop_forecasts(plant, [day], as_of=before) == (manual,)
    for offset in (-2, 0, 1):
        acquisition(
            (plant.current_configuration, link),
            day=MONDAY.date() + offset * DAY,
            values=["1"] * 24,
            collected_at=before + 2 * HOUR,
            available_at=before + 2 * HOUR,
        )
    (provider,) = price_stop_forecasts(plant, [day], as_of=before + 2 * HOUR)
    assert (provider.evidence.cheap_count, provider.evidence.cheap_stops) == (2, 0)


def test_location_cutoff_and_partial_daylight(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.operations import activate_configuration
    from pyracast.regions.models import RegionStatus
    from pyracast.regions.operations import approve_location_change, request_location_change
    from pyracast.regions.review import set_review_status

    owner, plant = site("move")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(0, "1")])
    prices(5, now)
    day = delivery(plant, 5)
    original = price_stop_forecasts(plant, [day], as_of=now)
    later = now + HOUR
    monkeypatch.setattr(timezone, "now", lambda: later)
    change = request_location_change(
        Member(owner.member),
        owner.region.pk,
        owner.tenant.pk,
        expected_revision=owner.region.revision,
        latitude=41,
        longitude=36,
    )
    approve_location_change(owner.admin, change.pk, expected_revision=change.base_revision)
    plant.refresh_from_db()
    assert price_stop_forecasts(plant, [day], as_of=now) == original
    with pytest.raises(ValueError, match="Stale plant location"):
        price_stop_forecasts(plant, [day], as_of=later)
    owner.region.refresh_from_db()
    set_review_status(owner.region, RegionStatus.APPROVED, now=later)
    activate_configuration(
        owner.member, plant, owner.region, PlantParameters("Site", date(2026, 10, 1))
    )
    with pytest.raises(ValueError, match="Stale forecast"):
        price_stop_forecasts(plant, [day], as_of=later)
    assert price_stop_forecasts(plant, [day], as_of=now) == original
    end = now + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: end)
    upload(owner, plant, [meter(6, "1")])
    prices(10, end, 1, **{str(i): "0" for i in range(24)})
    (manual,) = price_stop_forecasts(
        plant, [delivery(plant, 10)], as_of=end, mode=Limit(Decimal(0))
    )
    # Sunset is between 17:00 and 17:30 Istanbul at the new site.
    assert [c.hour for c in manual.changes] == list(range(7, 18))


def test_missing_day_keeps_validation_and_evidence_reasons(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = site("no-price")
    now = MONDAY + 5 * DAY
    day = delivery(plant, 5)
    for value in ("NaN", "-1", "4500.01", "1.001"):
        (preview,) = price_stop_forecasts(plant, [day], as_of=now, mode=Limit(Decimal(value)))
        assert preview.decision.reason == "invalid firm limit"
    (valid,) = price_stop_forecasts(plant, [day], as_of=now, mode=Limit(Decimal(0)))
    assert valid.prices.bounds == (Decimal(0), Decimal(4500))
    assert valid.decision.reason == "no own output in spell"


def test_disabled_preview_only_reads_delivery_prices(market: None) -> None:
    from pyracast.method_forecasts.price_stop_delivery import StoredReader

    _, plant = site("off")
    with pytest.raises(ValueError, match="No capacity"):
        StoredReader(plant, MONDAY - 20 * DAY)
    now = MONDAY + 5 * DAY
    prices(5, now)
    with CaptureQueriesContext(connection) as queries:
        (off,) = price_stop_forecasts(plant, [delivery(plant, 5)], as_of=now, mode=Off())
    assert len(off.prices.hours) == 24
    sql = " ".join(q["sql"] for q in queries)
    assert "plants_productionobservation" not in sql
    assert "metering_epiassnapshot" not in sql


def test_partial_grid_output_closes_refused_zeros(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.incidents.candidates import RejectCandidate, review_candidate
    from pyracast.incidents.operations import save_incident
    from tests.support.stop_questions import asked_stop

    owner, plant = site("refused")
    now = MONDAY + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1, "2"), meter(2), meter(3)])
    for offset in (0, 1, 2, 3, 5):
        prices(offset, now)
    member = Member(owner.member)
    save_incident(
        member,
        owner.tenant.pk,
        owner.region.pk,
        plant.pk,
        kind="grid",
        title="Restriction",
        notes="",
        starts_at=meter(1).starts_at,
        ends_at=meter(1).ends_at,
        effect="grid_limit",
        grid_limit_mw=3,
        stations_out=[],
        available_dc_mw=None,
    )
    card = asked_stop(plant, meter(0).starts_at, meter(0).ends_at)
    review_candidate(
        member,
        owner.tenant.pk,
        owner.region.pk,
        plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate("Meter failed"),
    )
    (result,) = price_stop_forecasts(plant, [delivery(plant, 5)], as_of=now)
    assert result.evidence.stop_dates == (MONDAY.date() + 2 * DAY, MONDAY.date() + 3 * DAY)
    assert result.evidence.cheap_count == 2
    assert result.changes

    # The grid-limited production resolved the meter question before the pay change.
    # No positive output or cheap votes from that earlier spell may enter the fit.
    market_from(owner, plant, MONDAY.date() + 2 * DAY, now)
    before, after = delivery(plant, 1), delivery(plant, 5)
    with read_snapshot():
        (alone,) = price_stop_forecasts(plant, [after], as_of=now, mode=Limit(Decimal(0)))
        _, together = price_stop_forecasts(
            plant, [before, after], as_of=now, mode=Limit(Decimal(0))
        )
    assert alone == together
    assert alone.evidence.first_output is None
    assert alone.evidence.cheap_count == 0
    assert alone.evidence.last_output == MONDAY.date() + 3 * DAY
    assert alone.changes
