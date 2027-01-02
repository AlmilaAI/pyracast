from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.incidents.models import PlantIncident
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.register import Entry, record, revision
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts import price_stop_past, provisional_clock
from pyracast.method_forecasts.price_stop_limits import DEFAULT
from pyracast.method_forecasts.price_stop_rule import Limit, Mode, Off
from pyracast.method_forecasts.price_stops import Call, price_stop_calls
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from tests.support.domain import System, make_system
from tests.support.outage_records import record_outage
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)
ARRIVAL = datetime(2026, 12, 22, 13, 8, tzinfo=TIMEZONE)


def on(offset: int) -> date:
    return (MONDAY + offset * DAY).date()


def calls(
    plant: Plant, days: Sequence[date], *, as_of: datetime, mode: Mode = DEFAULT
) -> tuple[Call, ...]:
    found = price_stop_calls(plant, days, as_of=as_of, mode=mode)
    return tuple(found[day] for day in days)


def hours(call: Call) -> tuple[int, ...]:
    return tuple(price.start.astimezone(TIMEZONE).hour for price in call.hours)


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
    days = [on(n) for n in (2, 3, 4)]

    def correct() -> None:
        try:
            prices(3, now, 2, **{"12": "500"})
        finally:
            connections.close_all()

    with read_snapshot():
        with CaptureQueriesContext(connection) as queries:
            wed, thu, fri = calls(plant, days, as_of=now)
        assert not wed.hours
        assert not fri.hours
        assert hours(thu) == (12,)
        assert thu.evidence.cheap_count == 2
        assert fri.evidence.last_stops == 0
        with ThreadPoolExecutor(1) as pool:
            pool.submit(correct).result(timeout=10)
        with CaptureQueriesContext(connection) as one:
            assert calls(plant, [days[1]], as_of=now) == (thu,)
        assert len(queries) == len(one)
    with read_snapshot():
        assert not calls(plant, [days[1]], as_of=now)[0].hours
        assert not calls(second, [on(4)], as_of=now)[0].hours


def test_late_prices_and_sparse_revisions(market: None, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, plant = site("office")
    filing = MONDAY + 5 * DAY + timedelta(hours=15, minutes=30)
    monkeypatch.setattr(timezone, "now", lambda: filing)
    upload(owner, plant, [meter(0, "1")])
    day = on(6)
    limit = Limit(Decimal("170.01"))

    def preview(now: datetime) -> tuple[int, ...]:
        with read_snapshot():
            (result,) = calls(plant, [day], as_of=now, mode=limit)
        return hours(result)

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
        assert hours(calls(plant, [day], as_of=ARRIVAL, mode=Limit(Decimal(0)))[0]) == (12,)
        assert not calls(plant, [day], as_of=ARRIVAL, mode=Off())[0].hours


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
        (result,) = calls(plant, [on(3)], as_of=at)
        return result.evidence.cheap_count, len(result.hours)

    loss("price")
    assert check(now) == (2, 1)
    monkeypatch.setattr(timezone, "now", lambda: now + HOUR)
    upload(owner, plant, [meter(1, "1")])
    assert check(now + HOUR) == (2, 0)
    monkeypatch.setattr(timezone, "now", lambda: now + 2 * HOUR)
    loss("grid")
    assert check(now + 2 * HOUR) == (1, 0)
    assert check(now) == (2, 1)


def test_what_runs_or_stands_during_a_loss_does_not_teach_the_limit(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = site("remainder")
    now = MONDAY + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    # From the third day on a tenth of the panels gives 1 % of the plant's power: it runs.
    output = {-2: "1", 0: "0", 1: "0", 2: "0.1", 3: "0.1", 4: "0"}
    upload(owner, plant, [meter(day, value) for day, value in output.items()])
    for day in range(6):
        prices(day, now, 1, **{str(h): "0" if h == 12 and day != 2 else "150" for h in range(24)})
    lost = MONDAY + 2 * DAY
    loss = record_outage(owner, plant, lost, None, "reduced_capacity", panels_mw=1.2)
    (during,) = calls(plant, [on(5)], as_of=now)
    assert (during.evidence.cheap_count, during.evidence.stop_dates) == (2, (on(0), on(1)))
    assert during.decision.limit == 0
    # The plant is still expected to stand at the prices at which it stood before the loss.
    assert hours(during) == (12,)
    assert loss.ends_at is None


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
    days = [on(i) for i in (3, 4, 5)]
    assert calls(plant, days, as_of=now)[0].hours
    last, after, later = calls(plant, days, as_of=now + HOUR)
    assert last.payment.pay == "protected"
    assert not last.hours
    assert after.payment.start == start + 2 * DAY
    assert after.evidence.cheap_count == 0
    assert not later.hours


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
    days = [on(3)]

    def check(step: int) -> tuple[int, int]:
        (preview,) = calls(plant, days, as_of=now + step * HOUR)
        return preview.evidence.cheap_count, len(preview.hours)

    assert check(0) == (1, 0)
    prices(1, now + HOUR, 2, **{str(i): "500" for i in range(24) if i != 12})
    assert check(1) == (2, 1)
    (missing,) = calls(plant, [on(4)], as_of=now + HOUR)
    assert missing.decision.reason == "no complete final price day"
    prices(1, now + 2 * HOUR, 3, **{"12": "0"})
    assert check(2) == (2, 1)
    prices(1, now + 3 * HOUR, 4, **{"12": "400"})
    assert check(3) == (1, 0)
    assert calls(plant, [], as_of=now) == ()
    with pytest.raises(ValueError, match="Istanbul"):
        calls(plant, days, as_of=MONDAY - 20 * DAY)
    with pytest.raises(ValueError, match="read snapshot"), transaction.atomic():
        calls(plant, days, as_of=now)


def test_meter_change_disconnect_and_public_conflict(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.operations import activate_configuration
    from tests.support.meter_periods import Meter, attach, detach

    owner, plant = site("period")
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(-2, "1"), meter(0), meter(1)])
    for offset in (0, 1, 6):
        prices(offset, now)
    day = on(6)
    assert calls(plant, [day], as_of=now)[0].hours
    activate_configuration(
        owner.member, plant, owner.region, PlantParameters("Site", date(2026, 10, 2))
    )
    assert calls(plant, [day], as_of=now)[0].hours
    detach(monkeypatch, plant, owner.admin, now + HOUR)
    (blocked,) = calls(plant, [day], as_of=now + HOUR)
    assert blocked.payment.pay == "unverified identity"
    assert not blocked.hours
    attach(monkeypatch, plant, owner.admin, now + 2 * HOUR, Meter(3208, code="40W000005014943Y"))
    plant.refresh_from_db()
    (protected,) = calls(plant, [day], as_of=now + 2 * HOUR)
    assert protected.payment.pay == "protected"
    assert not protected.hours
    assert calls(plant, [day], as_of=now)[0].hours
    # Whatever is known of its pay and meter, the firm's own limit counts.
    for later in (now + HOUR, now + 2 * HOUR):
        assert hours(calls(plant, [day], as_of=later, mode=Limit(Decimal(0)))[0]) == (12,)


def test_a_battery_behind_the_meter_and_a_stale_location(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.capacity import plant_capacity
    from tests.support.plant_operations import replace_capacity_rows

    owner, plant = site("inverter")
    now = MONDAY + 17 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    upload(owner, plant, [meter(0, "1"), meter(1)])
    (first,) = plant_capacity(plant)[1]
    replace_capacity_rows(
        plant,
        (
            first,
            replace(
                first,
                entry=2,
                first_day=MONDAY.date() + DAY,
                storage=replace(first.storage, present=True),
            ),
        ),
    )
    prices(18, now)
    day = on(18)
    (preview,) = calls(plant, [day], as_of=now)
    assert preview.decision.reason == "no panel-only capacity"
    assert hours(calls(plant, [day], as_of=now, mode=Limit(Decimal(0)))[0]) == (12,)
    assert preview.evidence.last_output == MONDAY.date()
    plant.region_id += 1
    with pytest.raises(ValueError, match="Stale plant location"):
        calls(plant, [day], as_of=now)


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
    start = on(0)
    day = on(5)
    mode = Limit(Decimal(0))
    (missing,) = calls(plant, [start], as_of=now)
    assert not missing.evidence.last_output
    ended = MarketDecision(
        first_day=now.date(),
        is_final=True,
        read_on=now.date(),
        recorded_at=now,
        title="End price bounds",
    )
    assert record(Entry(ended, {"market.priceCeiling": None}), revision())
    (unbounded,) = calls(plant, [day], as_of=now, mode=mode)
    assert hours(unbounded) == (12,)
    assert len(unbounded.prices.hours) == 24
    MarketPrice.objects.create(
        series=PriceSeries.DAY_AHEAD,
        starts_at=now + timedelta(minutes=1),
        price=Decimal(1),
        first_seen_at=now,
        publication=2,
    )
    (malformed,) = calls(plant, [day], as_of=now, mode=mode)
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


SETTLED: list[str | None] = [str(mwh) for mwh in [0] * 9 + [1, 3, 5, 7, 7, 5, 3, 1] + [0] * 7]
EARLY = [*SETTLED[1:], "0"]


def paired_plant(
    monkeypatch: pytest.MonkeyPatch, *, shifted: bool
) -> tuple[System, Plant, tuple[PlantConfiguration, EpiasConnection]]:
    from tests.support.meter_periods import Meter, attach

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
    for offset in range(-20, -13):
        day = MONDAY.date() + offset * DAY
        acquisition(source, day=day, values=EARLY if shifted else SETTLED)
        acquisition(source, "settlement_injection", day=day, values=SETTLED)
    return owner, plant, source


def test_restart_reads_a_new_price_and_assesses_each_meter_day_once(
    market: None, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    monkeypatch.setattr(price_stop_past, "_settled", {})
    _, plant, _ = paired_plant(monkeypatch, shifted=False)
    now = MONDAY + 5 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    grid_fee(date(2026, 1, 1), MONDAY, transmission="170")
    price_stop_past.enter_past_price_stops(now)
    assert not PlantIncident.objects.filter(plant=plant).exists()

    price_stop_past._settled.clear()
    prices(0, now)
    with patch.object(provisional_clock, "assess", wraps=provisional_clock.assess) as assessed:
        price_stop_past.enter_past_price_stops(now)
    stop = PlantIncident.objects.get(plant=plant, automatic=True, planned=True)
    assert stop.starts_at == MONDAY + 12 * HOUR
    assert assessed.call_count == 7


@pytest.mark.parametrize(("shifted", "recover"), [(True, False), (False, False), (True, True)])
def test_provisional_stops_train_the_limit_only_with_a_reliable_clock(
    market: None, monkeypatch: pytest.MonkeyPatch, shifted: bool, recover: bool
) -> None:
    owner, plant, source = paired_plant(monkeypatch, shifted=shifted)
    now = MONDAY + 5 * DAY
    if recover:
        for i in range(5):
            prices(i, now)
            if i < 3:
                acquisition(source, day=MONDAY.date() + i * DAY, values=SETTLED)
        first, last = on(2), on(4)
        early_day, recovered = calls(plant, [first, last], as_of=now)
        assert early_day.evidence.cheap_count == 0
        assert recovered.evidence.cheap_count == 3
        assert calls(plant, [first], as_of=now) == (early_day,)
        assert calls(plant, [last], as_of=now) == (recovered,)
        return
    for i in (0, 1):
        prices(i, now)
        acquisition(source, day=MONDAY.date() + i * DAY, values=["0"] * 24)
    prices(3, now)
    (preview,) = calls(plant, [on(3)], as_of=now)
    assert preview.evidence.first_output == MONDAY.date() - 20 * DAY
    assert preview.evidence.cheap_count == (0 if shifted else 2)
    assert bool(preview.hours) is not shifted

    market_from(owner, plant, date(2026, 12, 1), now)
    acquisition(source, day=MONDAY.date() - 2 * DAY, values=EARLY if shifted else SETTLED)
    november, december = on(-14), on(3)
    with read_snapshot():
        with CaptureQueriesContext(connection) as single:
            (alone,) = calls(plant, [december], as_of=now)
        with CaptureQueriesContext(connection) as batch:
            prior, together = calls(plant, [november, december], as_of=now)
        assert len(single) == len(batch)
        assert alone == together
        assert calls(plant, [december, november], as_of=now) == (alone, prior)
    assert alone.evidence.first_output == (None if shifted else MONDAY.date() - 2 * DAY)
    assert alone.evidence.cheap_count == (0 if shifted else 2)
    assert hours(alone) == (() if shifted else (12,))


def test_first_connection_separates_manual_history_and_restores_provider(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.meter_periods import Meter, attach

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
    day = on(3)
    (manual,) = calls(plant, [day], as_of=before)
    assert manual.hours
    link = attach(monkeypatch, plant, owner.admin, before + HOUR, Meter(2, 77))
    plant.refresh_from_db()
    assert plant.current_configuration
    (empty,) = calls(plant, [day], as_of=before + HOUR)
    assert empty.evidence.last_output is None
    assert not empty.hours
    assert calls(plant, [day], as_of=before) == (manual,)
    for offset in (-2, 0, 1):
        acquisition(
            (plant.current_configuration, link),
            day=MONDAY.date() + offset * DAY,
            values=["1"] * 24,
            collected_at=before + 2 * HOUR,
            available_at=before + 2 * HOUR,
        )
    (provider,) = calls(plant, [day], as_of=before + 2 * HOUR)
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
    day = on(5)
    original = calls(plant, [day], as_of=now)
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
    assert calls(plant, [day], as_of=now) == original
    with pytest.raises(ValueError, match="Stale plant location"):
        calls(plant, [day], as_of=later)
    owner.region.refresh_from_db()
    set_review_status(owner.region, RegionStatus.APPROVED, now=later)
    activate_configuration(
        owner.member, plant, owner.region, PlantParameters("Site", date(2026, 10, 1))
    )
    assert calls(plant, [day], as_of=now) == original
    end = now + 6 * DAY
    monkeypatch.setattr(timezone, "now", lambda: end)
    upload(owner, plant, [meter(6, "1")])
    prices(10, end, 1, **{str(i): "0" for i in range(24)})
    (manual,) = calls(plant, [on(10)], as_of=end, mode=Limit(Decimal(0)))
    # Sunset is between 17:00 and 17:30 Istanbul at the new site.
    assert hours(manual) == tuple(range(7, 18))


def test_a_day_without_prices_and_a_plant_without_output_name_their_reason(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = site("no-price")
    now = MONDAY + 5 * DAY
    day = on(5)
    (unpriced,) = calls(plant, [day], as_of=now, mode=Limit(Decimal(0)))
    assert unpriced.decision.reason == "no complete final price day"
    (unseen,) = calls(plant, [day], as_of=now)
    assert unseen.decision.reason == "no own output in spell"


@pytest.mark.parametrize("mode", [Off(), Limit(Decimal(0))])
def test_without_a_limit_to_learn_only_delivery_prices_are_read(market: None, mode: Mode) -> None:
    _, plant = site("off")
    now = MONDAY + 5 * DAY
    prices(5, now)
    with CaptureQueriesContext(connection) as queries:
        (call,) = calls(plant, [on(5)], as_of=now, mode=mode)
    assert len(call.prices.hours) == 24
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
    (result,) = calls(plant, [on(5)], as_of=now)
    assert result.evidence.stop_dates == (MONDAY.date() + 2 * DAY, MONDAY.date() + 3 * DAY)
    assert result.evidence.cheap_count == 2
    assert result.hours

    # The grid-limited production resolved the meter question before the pay change.
    # No positive output or cheap votes from that earlier spell may enter the fit.
    market_from(owner, plant, MONDAY.date() + 2 * DAY, now)
    before, after = on(1), on(5)
    with read_snapshot():
        (alone,) = calls(plant, [after], as_of=now)
        _, together = calls(plant, [before, after], as_of=now)
    assert alone == together
    assert alone.evidence.first_output is None
    assert alone.evidence.cheap_count == 0
    assert alone.evidence.last_output == MONDAY.date() + 3 * DAY
    assert alone.decision.reason == "fewer than two stop dates"


def test_the_cap_of_a_reading_day_follows_the_fee_and_a_firms_own_limit_may_exceed_it(
    market: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    grid_fee(date(2026, 1, 1), MONDAY - DAY, transmission="170.39")
    grid_fee(date(2027, 1, 1), MONDAY - DAY, transmission="273.62")
    owner, plant = site("cap")
    now = MONDAY + 25 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    # MONDAY = 2026-12-14: offset 17 is 2026-12-31, offset 18 is 2027-01-01.
    upload(
        owner,
        plant,
        [
            meter(12, "5"),
            meter(14, "0"),
            meter(15, "0"),
            meter(17, "0"),
            meter(18, "0"),
            meter(19, "0"),
            meter(20, "0", 14),
        ],
    )
    for offset, price in ((14, "0"), (15, "0"), (17, "350"), (18, "350")):
        prices(offset, now, 1, **{str(h): price if h == 12 else "500" for h in range(24)})
    # Delivery days: 19=Jan 2 (reads <= Dec 31), 20=Jan 3, 21=Jan 4, 22=Jan 5, 23=Jan 6.
    prices(19, now, 1, **{str(h): {12: "410.43", 13: "350"}.get(h, "500") for h in range(24)})
    prices(
        20,
        now,
        1,
        **{str(h): {12: "350", 13: "350.01", 14: "410.44"}.get(h, "500") for h in range(24)},
    )
    prices(21, now, 1, **{str(h): {12: "410.43", 13: "410.44"}.get(h, "500") for h in range(24)})
    prices(22, now, 1, **{str(h): "410.44" if h == 12 else "500" for h in range(24)})
    prices(23, now, 1, **{str(h): "420" for h in range(24)})

    jan2, jan3, jan4, jan5 = calls(plant, [on(19), on(20), on(21), on(22)], as_of=now)
    assert (jan2.decision.limit, hours(jan2)) == (Decimal("273.62"), ())
    assert (jan3.decision.limit, hours(jan3)) == (Decimal(350), (12,))
    assert (jan4.decision.limit, hours(jan4)) == (Decimal("410.43"), (12,))
    assert (jan5.decision.limit, hours(jan5)) == (Decimal("410.43"), ())

    (firm,) = calls(plant, [on(23)], as_of=now, mode=Limit(Decimal(450)))
    assert (firm.decision.limit, firm.decision.reason) == (Decimal(450), "firm limit")
    assert hours(firm) == tuple(range(8, 18))
