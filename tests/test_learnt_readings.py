from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast

import numpy as np
import pytest
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import FloatArray, MeterHour, PlantFacts, Site
from pyracast.hosted_weather.models import SatelliteLightDay
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.incidents.models import StopDecision, StopVerdict
from pyracast.incidents.operations import save_incident, settle_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import yesterday
from pyracast.method_forecasts.clock_evidence import effect
from pyracast.method_forecasts.inputs import (
    Prepared,
    WeatherSite,
    for_target,
    ordinary_history,
    prepare,
    recorded_call,
    recorded_inputs_match,
)
from pyracast.method_forecasts.learnt_readings import LiveReadings
from pyracast.method_forecasts.models import SettledTermsMonth
from pyracast.method_forecasts.stored_light import stored_light_of_days
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.satellite import LIGHT_MODELS
from pyracast.plants import present_version
from pyracast.plants.models import MethodIssueOrigin, PlantConfiguration, ProductionObservation
from tests.support.method_issues import SLOT, capacity_of, enroll, neutral_plant
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition, solar_only
from tests.support.retrospective import held_issue

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
LAST = SLOT.date() - DAY
OPEN_DAYS = 7
LAST_SETTLED = LAST - OPEN_DAYS * DAY
PROFILE = np.array([0] * 8 + [2, 6, 7, 9, 10, 9, 7, 5, 1] + [0] * 7, dtype=np.float64)
LATE = 3
STOOD = 5


class Meter:
    """A plant whose live meter shows each hour `LATE` hours after the settled one."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        settled_days: int,
        *,
        broken_days: int = 0,
        stood: slice | None = None,
        stood_days: int = 1,
        scale: float = 1,
        scale_back_on: date | None = None,
        live_from: date = date.min,
    ) -> None:
        """`stood` are hours without output on the days before the last."""
        system, plant = neutral_plant(monkeypatch)
        self.member = Member(system.member)
        configuration = plant.current_configuration
        assert configuration is not None
        self.configuration: PlantConfiguration = configuration
        facts = enroll(system, plant, monkeypatch)
        self.site = solar_only(
            WeatherSite(
                PlantFacts(Site(39, 35, 1000), configuration.timezone, (), ()),
                facts,
                capacity_of(plant),
                SLOT,
                Mode.PAID,
                configuration.measurement_basis,
            )
        )
        self.source = configuration, provider(system, plant)
        self.first = LAST_SETTLED - (settled_days - 1) * DAY
        self.days = [self.first + n * DAY for n in range(settled_days + OPEN_DAYS)]
        random = np.random.default_rng(11)
        weather = random.uniform(0.4, 1, (len(self.days), 1))
        clouds = random.uniform(0.8, 1, (len(self.days), 24))
        self.truth: FloatArray = np.round(PROFILE * weather * clouds, 3)
        if stood:
            self.truth[-1 - stood_days : -1, stood] = 0
        live = np.roll(self.truth.ravel(), LATE).reshape(self.truth.shape)
        for row, day in enumerate(self.days):
            if scale_back_on is None or day < scale_back_on:
                live[row] = np.round(live[row] * scale, 3)
        if broken_days:
            live[-broken_days:] = np.roll(self.truth, -LATE, axis=1)[-broken_days:]
        for row, day in enumerate(self.days):
            if day >= live_from:
                acquisition(self.source, day=day, values=list(map(str, live[row])))
            if day <= LAST_SETTLED:
                self.settle(day)

    def settle(self, day: date, values: FloatArray | None = None) -> None:
        shown = self.truth[self.days.index(day)] if values is None else values
        acquisition(self.source, "settlement_injection", day=day, values=list(map(str, shown)))

    def hours(self, first: date) -> tuple[MeterHour, ...]:
        """The settled truth from one day on, without the last hours of the last day: the live
        meter shows them on the next one."""
        known = tuple(
            MeterHour(local_day_bounds(day, TIMEZONE.key)[0] + hour * HOUR, float(energy))
            for day, row in zip(self.days, self.truth, strict=True)
            if day >= first
            for hour, energy in enumerate(row)
        )
        return known[:-LATE]


@pytest.fixture
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(present_version, "SETTLED_TERMS", True)


def _pin(prepared: Prepared) -> dict[str, object]:
    pin = prepared.manifest["provisional_clock"]
    assert isinstance(pin, dict)
    return pin


def _of(prepared: Prepared, first: date) -> list[tuple[datetime, float]]:
    start = local_day_bounds(first, TIMEZONE.key)[0]
    return [(hour.start, hour.energy_mwh) for hour in prepared.meter if hour.start >= start]


def test_open_days_are_learnt_as_the_settled_meter_would_have_read_them(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)
    prepared = prepare(meter.site, SLOT, {})
    assert dict(_of(prepared, meter.first)) == pytest.approx(
        {hour.start: hour.energy_mwh for hour in meter.hours(meter.first)}, abs=1e-4
    )
    pin = _pin(prepared)
    assert pin["days"] == {
        (LAST_SETTLED + n * DAY).isoformat(): "settled_terms" for n in range(1, OPEN_DAYS + 1)
    }
    assert pin["settled_through"] == LAST_SETTLED.isoformat()
    midnight = local_day_bounds(LAST, TIMEZONE.key)[1].astimezone(UTC)
    ((start, end, _),) = cast(list[tuple[str, str, int]], pin["applied"])
    assert (start, end) == ((midnight - LATE * HOUR).isoformat(), midnight.isoformat())

    monkeypatch.setattr(present_version, "SETTLED_TERMS", False)
    before = prepare(meter.site, SLOT, {})
    assert "provisional_clock" not in before.manifest
    assert _of(before, LAST_SETTLED + DAY) != _of(prepared, LAST_SETTLED + DAY)
    assert _of(before, meter.first)[: 30 * 24] == _of(prepared, meter.first)[: 30 * 24]
    assert ordinary_history(prepared).meter == before.meter


def test_a_stored_forecast_is_replayed_by_its_own_record(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)
    chosen = prepare(meter.site, SLOT, {})
    # Neither the switch nor what became known since changes what it learnt from.
    monkeypatch.setattr(present_version, "SETTLED_TERMS", False)
    for n in range(1, OPEN_DAYS + 1):
        meter.settle(LAST_SETTLED + n * DAY)
    assert _replayed(meter, chosen).meter == chosen.meter


def test_a_persons_own_entry_stands(monkeypatch: pytest.MonkeyPatch, switched_on: None) -> None:
    meter = Meter(monkeypatch, 30)
    noon = local_day_bounds(LAST - DAY, TIMEZONE.key)[0] + 12 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    configuration = meter.configuration
    ProductionObservation.objects.create(
        plant_id=configuration.plant_id,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=noon,
        ends_at=noon + HOUR,
        energy_mwh=1.234,
        quality="valid",
        source="Meter file",
        recorded_by_id=configuration.created_by_id,
    )
    learnt = dict(_of(prepare(meter.site, SLOT, {}), LAST - DAY))
    truth = {hour.start: hour.energy_mwh for hour in meter.hours(LAST - DAY)}
    assert learnt[noon] == 1.234
    assert learnt[noon + HOUR] == pytest.approx(truth[noon + HOUR], abs=1e-4)


def _replayed(meter: Meter, chosen: Prepared) -> Prepared:
    day = chosen.target_days[0]
    held = held_issue(
        meter.site.facts,
        day=day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        cutoff_at=SLOT,
        inputs=chosen.manifest | {"target_runs": chosen.target_runs[day.isoformat()]},
    )
    held.refresh_from_db()
    replay = recorded_call(held).prepare()
    assert recorded_inputs_match(held, replay)
    return replay


@pytest.mark.parametrize("recorded", [False, True], ids=["found by its zeros", "entered"])
def test_a_stop_leaves_out_the_hours_it_stood_and_no_others(
    monkeypatch: pytest.MonkeyPatch, switched_on: None, recorded: bool
) -> None:
    # Longer than the live clock is late: two of its hours are left out by both clocks.
    meter = Meter(monkeypatch, 30, stood=slice(9, 9 + STOOD))
    noon = local_day_bounds(LAST - DAY, TIMEZONE.key)[0] + 12 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    if recorded:
        # A person enters when the plant stood, not when the live meter shows it.
        plant = meter.configuration.plant
        save_incident(
            meter.member,
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="grid",
            title="Grid stopped",
            notes="",
            starts_at=noon - 3 * HOUR,
            ends_at=noon + (STOOD - 3) * HOUR,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
    else:
        StopDecision.objects.create(
            plant_id=meter.configuration.plant_id,
            starts_at=noon,
            ends_at=noon + STOOD * HOUR,
            still_standing=False,
            verdict=StopVerdict.OLDER,
            engine_version="stops-1",
            evidence={"proven": [(noon + n * HOUR).isoformat() for n in range(STOOD)]},
            decided_at=SLOT - 2 * HOUR,
        )
    chosen = prepare(meter.site, SLOT, {})
    learnt = dict(_of(chosen, meter.first))
    produced = {hour.start: hour.energy_mwh for hour in meter.hours(meter.first)}
    for n in range(STOOD):
        del produced[noon + (n - LATE) * HOUR]
    assert learnt == pytest.approx(produced, abs=1e-4)
    assert _replayed(meter, chosen).meter == chosen.meter


def test_stops_at_low_prices_that_are_learnt_speak_against_no_day(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30, stood=slice(12, 17), stood_days=5)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)

    def treated(*, learns: bool | None = None) -> tuple[Prepared, set[str]]:
        prepared = prepare(meter.site, SLOT, {}, learns_price_stops=learns)
        return prepared, set(cast(dict[str, str], _pin(prepared)["days"]).values())

    _, unknown = treated()
    assert unknown != {"settled_terms"}
    plant = meter.configuration.plant
    for n in range(1, 6):
        start = local_day_bounds(LAST - n * DAY, TIMEZONE.key)[0] + 12 * HOUR
        prices = tuple((start + hour * HOUR, Decimal(0)) for hour in range(5))
        call = PriceCall("rule", Decimal(10), {"scheme": "market"}, prices)
        with transaction.atomic():
            assert settle_price_calls(plant, (start, start + 5 * HOUR), call)
    learning, treatments = treated(learns=True)
    assert treatments == {"settled_terms"}
    assert dict(_of(learning, meter.first)) == pytest.approx(
        {hour.start: hour.energy_mwh for hour in meter.hours(meter.first)}, abs=1e-4
    )
    leaving_out, treatments = treated(learns=False)
    assert treatments == {"settled_terms"}
    assert len(learning.meter) - len(leaving_out.meter) == 5 * 5


def test_too_short_a_proof_leaves_the_readings_as_they_are(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 24)
    on = prepare(meter.site, SLOT, {})
    monkeypatch.setattr(present_version, "SETTLED_TERMS", False)
    before = prepare(meter.site, SLOT, {})
    assert on.manifest == before.manifest
    # Nor is there a mapping to compare a month by.
    asked = prepare(meter.site, SLOT, {}, live_readings=LiveReadings.SETTLED_TERMS)
    assert asked.meter == before.meter


def _shine(meter: Meter) -> None:
    """The satellites saw as much light on each day as its settled output needs."""
    latitude, longitude = (coordinate_decimal(x) for x in (39.0, 35.0))
    by_day: dict[date, list[float]] = {}
    for hour in meter.hours(meter.first):
        start = hour.start.astimezone(UTC)
        by_day.setdefault(start.date(), [0.0] * 24)[start.hour] = hour.energy_mwh * 80
    SatelliteLightDay.objects.bulk_create(
        SatelliteLightDay(
            latitude=latitude,
            longitude=longitude,
            utc_date=day,
            ghi_wm2=dict.fromkeys(LIGHT_MODELS, seen),
            cell_latitude=39,
            cell_longitude=35,
            request={},
            fetched_at=SLOT + 30 * DAY,
        )
        for day, seen in by_day.items()
    )


def test_the_light_shows_that_a_wrong_scale_was_put_right(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30, scale=4, scale_back_on=LAST_SETTLED + DAY)
    # Nothing but the light can tell a repaired meter from four dark days.
    assert set(cast(dict[str, str], _pin(prepare(meter.site, SLOT, {}))["days"]).values()) == {
        "settled_terms"
    }
    _shine(meter)
    prepared = prepare(meter.site, SLOT, {})
    pin = _pin(prepared)
    assert set(cast(dict[str, str], pin["days"]).values()) == {"clock_only"}
    assert dict(_of(prepared, LAST_SETTLED + 2 * DAY)) == pytest.approx(
        {hour.start: hour.energy_mwh for hour in meter.hours(LAST_SETTLED + 2 * DAY)}, abs=1e-2
    )


def test_light_counts_from_when_a_live_forecast_could_have_had_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meter = Meter(monkeypatch, 2)
    _shine(meter)
    noon = local_day_bounds(LAST, TIMEZONE.key)[0] + 12 * HOUR
    row = SatelliteLightDay.objects.get(utc_date=LAST)
    seen = row.ghi_wm2[LIGHT_MODELS[0]]
    # One satellite is silent and another one sees double: the middle one counts.
    row.ghi_wm2 = dict(zip(LIGHT_MODELS, ([None] * 24, seen, seen), strict=True))
    row.save()
    # Fetched a month later, as every row is; the hour from eleven came two hours after its end.
    for known_at, hours in ((noon + 2 * HOUR, 12), (noon + 2 * HOUR - HOUR / 60, 11)):
        found = stored_light_of_days(39, 35, TIMEZONE.key, LAST, LAST, known_at)
        assert found[LAST] == pytest.approx(80 * meter.truth[-1][:hours].sum())


def test_a_past_day_that_learns_from_settled_days_alone_stays_as_it_is(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)
    past = replace(meter.site, slot=datetime.combine(LAST_SETTLED, SLOT.time(), UTC))
    on = prepare(past, SLOT, {}, meter_known_by=SLOT)
    assert "provisional_clock" not in on.manifest
    today = prepare(meter.site, SLOT, {}, target_days=(LAST + DAY, LAST + 2 * DAY))
    # Two days that read the meter to other days have each a record of their own.
    until = [_pin(for_target(today, day))["through"] for day in today.target_days]
    assert until == [(LAST - DAY).isoformat(), LAST.isoformat()]


def test_a_past_day_before_the_first_settled_one_stays_as_it_is(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)
    day = meter.first + DAY
    past = replace(meter.site, slot=datetime.combine(day, SLOT.time(), UTC))
    on = prepare(past, SLOT, {}, meter_known_by=SLOT, target_days=(day, day + DAY))
    assert on.meter
    assert "provisional_clock" not in on.manifest


def _settle_in_the_dark(meter: Meter) -> list[date]:
    dark = [meter.first + n * DAY for n in (3, 4)]
    for day in dark:
        shifted = np.roll(meter.truth[meter.days.index(day)], 12)
        acquisition(
            meter.source,
            "settlement_injection",
            day=day,
            minute=5,
            values=list(map(str, shifted)),
        )
    return dark


def test_days_settled_in_the_dark_are_not_learnt(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 24)
    dark = _settle_in_the_dark(meter)
    on = prepare(meter.site, SLOT, {})
    learnt = {hour.start.astimezone(TIMEZONE).date() for hour in on.meter}
    assert set(meter.days) - learnt == set(dark)
    assert _pin(on)["settled_in_the_dark"] == [day.isoformat() for day in dark]
    monkeypatch.setattr(present_version, "SETTLED_TERMS", False)
    before = prepare(meter.site, SLOT, {})
    assert "provisional_clock" not in before.manifest
    assert len(before.meter) - len(on.meter) == 2 * 24
    assert ordinary_history(on).meter == before.meter


def test_days_settled_in_the_dark_are_not_learnt_before_the_first_live_reading(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 24, live_from=LAST_SETTLED)
    past = replace(meter.site, slot=datetime.combine(LAST_SETTLED - DAY, SLOT.time(), UTC))
    before = prepare(past, SLOT, {}, meter_known_by=SLOT)
    assert "provisional_clock" not in before.manifest
    dark = _settle_in_the_dark(meter)
    on = prepare(past, SLOT, {}, meter_known_by=SLOT)
    learnt = {hour.start.astimezone(TIMEZONE).date() for hour in before.meter}
    assert {hour.start.astimezone(TIMEZONE).date() for hour in on.meter} == learnt - set(dark)
    assert _pin(on)["settled_in_the_dark"] == [day.isoformat() for day in dark]


def test_two_settled_months_that_were_worse_switch_it_off_until_two_are_not(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)

    def is_on() -> bool:
        return "provisional_clock" in prepare(meter.site, SLOT, {}).manifest

    def finished(
        month: int, added: float, energy: float = 1000, at: datetime = SLOT - HOUR
    ) -> None:
        SettledTermsMonth.objects.create(
            plant_id=meter.configuration.plant_id,
            month=date(2026, month, 1),
            energy_mwh=energy,
            added_miss_mwh=added,
            finished_at=at,
        )

    finished(5, 50)
    # One month is no two, and one without a comparison is none.
    finished(6, 0, energy=0)
    assert is_on()
    finished(7, -44.1)
    assert is_on()
    finished(8, 50.2, at=SLOT + HOUR)
    # Unknown to a forecast made before it was found.
    assert is_on()
    SettledTermsMonth.objects.filter(month__month=8).update(finished_at=SLOT - HOUR)
    assert not is_on()
    finished(9, 0, energy=0)
    finished(10, 0, energy=0)
    assert not is_on()
    SettledTermsMonth.objects.filter(month__month=10).update(energy_mwh=1000, added_miss_mwh=-44.2)
    assert is_on()


def test_yesterday_is_judged_as_it_is_learnt(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30)
    today = SLOT.date()
    prepared = prepare(
        meter.site, SLOT, {}, target_days=(today,), meter_known_by=SLOT, read_through=LAST
    )
    assert yesterday.unreadable(prepared) is None
    assert prepared.filed is not None
    truth = {hour.start: hour.energy_mwh for hour in meter.hours(LAST)}
    assert {hour: energy for hour, energy in prepared.filed.items() if hour in truth} == (
        pytest.approx(truth, abs=1e-4)
    )


@pytest.mark.parametrize("ahead", [(0,), (1, 2), (3,)])
def test_the_newest_day_that_is_read_belongs_to_one_near_day(
    monkeypatch: pytest.MonkeyPatch, switched_on: None, ahead: tuple[int, ...]
) -> None:
    meter = Meter(monkeypatch, 30)
    days = tuple(LAST + timedelta(days=n) for n in ahead)
    with pytest.raises(ValueError, match="one target day alone"):
        prepare(meter.site, SLOT, {}, target_days=days, meter_known_by=SLOT, read_through=LAST)


def test_a_yesterday_that_fits_neither_way_is_refused_for_its_clock(
    monkeypatch: pytest.MonkeyPatch, switched_on: None
) -> None:
    meter = Meter(monkeypatch, 30, broken_days=4)
    prepared = prepare(
        meter.site, SLOT, {}, target_days=(SLOT.date(),), meter_known_by=SLOT, read_through=LAST
    )
    days = cast(dict[str, str], _pin(prepared)["days"])
    assert days[LAST.isoformat()] == "left_out"
    assert not _of(prepared, LAST)
    assert yesterday.unreadable(prepared) == yesterday.Refusal.CLOCK


def test_a_renewal_asks_whether_the_rule_did_something_else() -> None:
    days = {"2026-11-21": "settled_terms"}
    pin = {"applied": [], "mapping": {"weights": [0, 1]}, "days": days, "cutoff": "a"}
    shown = {"provisional_clock": pin}
    assert effect(shown) == effect({"provisional_clock": pin | {"cutoff": "b"}})
    assert effect(shown) != effect({"provisional_clock": pin | {"mapping": {"weights": [1, 0]}}})
    assert effect(shown) != effect({"provisional_clock": pin | {"days": {}}})
    assert effect({}) == effect({"provisional_clock": {"applied": None, "mapping": None}})
