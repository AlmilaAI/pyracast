import hashlib
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import pytest
from django.conf import LazySettings

from tests.support.method_issues import SLOT, capacity_of

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import MemberRun
    from pyracast.method_forecasts.assemble import StoredWeather

TODAY = SLOT.date()
TOMORROW = TODAY + timedelta(days=1)
AFTER = TODAY + timedelta(days=2)


def weather(
    pk: int,
    first: datetime,
    *,
    kind: Literal["single_run", "fixed_24h"] = "single_run",
    missing: tuple[str, int] | None = None,
    fetched: datetime = SLOT,
) -> StoredWeather:
    from pyracast.forecast_method.contract import Member, WeatherHour
    from pyracast.method_forecasts.assemble import StoredWeather

    hours = tuple(
        WeatherHour(
            first + timedelta(hours=index),
            None if missing == ("ghi", index) else 400.0,
            None if missing == ("dni", index) else 500.0,
            None if missing == ("dhi", index) else 100.0,
            None if missing == ("temperature", index) else 15.0,
            None,
        )
        for index in range(72 if kind == "single_run" else 24)
    )
    return StoredWeather(
        id=pk,
        member=Member.ICON_GLOBAL,
        kind=kind,
        initialised_at=first if kind == "single_run" else None,
        hours=hours,
        fetched_at=fetched,
        available_at=fetched,
        sha256=f"{pk:064x}",
        elevation_m=1000,
    )


def chosen_runs(
    slot: datetime, days: tuple[date, ...], *rows: StoredWeather
) -> tuple[MemberRun, ...]:
    from pyracast.forecast_method.contract import PlantFacts, Site
    from pyracast.method_forecasts.assemble import assemble_with_weather

    plant = PlantFacts(Site(39, 35, 1000), "Europe/Istanbul", (), ())
    inputs, _ = assemble_with_weather(plant, slot, days[0], rows, (), as_of=slot, target_days=days)
    return inputs.runs


def test_one_run_preserves_local_midnights_for_both_target_days() -> None:
    row = weather(1, datetime(2026, 11, 28, tzinfo=UTC))
    targets = chosen_runs(SLOT, (TOMORROW, AFTER), row)
    assert tuple(run.day for run in targets) == (TOMORROW, AFTER)
    assert targets[0].hours == row.hours[21:45]
    assert targets[1].hours == row.hours[45:69]


def test_evening_icon_is_used_only_for_the_day_after_with_the_usual_history() -> None:
    from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
    from pyracast.method_forecasts.assemble import assemble_with_weather, history_digest

    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    today, tomorrow, after = (date(2026, 12, day) for day in (3, 4, 5))
    dates = (today, tomorrow, after)
    site = Site(39, 35, 1000)
    zone = "Europe/Istanbul"
    midnight = weather(1, datetime(2026, 12, 2, tzinfo=UTC))
    evening = weather(2, datetime(2026, 12, 2, 18, tzinfo=UTC))
    gate = weather(3, datetime(2026, 12, 3, tzinfo=UTC))
    held = (midnight, evening)
    assert tuple((run.day, run.initialised_at) for run in chosen_runs(reference, dates, *held)) == (
        (today, midnight.initialised_at),
        (tomorrow, midnight.initialised_at),
        (after, evening.initialised_at),
    )
    assert tuple(
        (run.day, run.initialised_at) for run in chosen_runs(reference, dates, *held, gate)
    ) == tuple((day, gate.initialised_at) for day in dates)
    assert tuple(
        (run.day, run.initialised_at) for run in chosen_runs(reference, dates, evening)
    ) == ((after, evening.initialised_at),)

    history_start = date(2026, 12, 1)
    plant = PlantFacts(site, zone, (DatedFacts(history_start, 92, 70),), ())
    history = weather(4, datetime(2026, 11, 30, tzinfo=UTC))
    usual, _ = assemble_with_weather(
        plant, reference, history_start, (history, midnight), (), as_of=reference
    )
    fallback, _ = assemble_with_weather(
        plant, reference, history_start, (history, *held), (), as_of=reference
    )
    assert usual.history
    assert history_digest(usual.history) == history_digest(fallback.history)


@pytest.mark.parametrize(
    ("missing", "chosen"),
    [
        (("ghi", 32), 2),
        (("dni", 32), 2),
        (("dhi", 32), 2),
        (("temperature", 32), 2),
        (("ghi", 22), 1),
        (None, 1),
    ],
)
def test_daylight_requires_all_radiation_components_and_temperature(
    missing: tuple[str, int] | None, chosen: int
) -> None:
    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    gate = weather(1, midnight, missing=missing)
    fallback = weather(2, midnight - timedelta(days=1))
    too_old = weather(3, midnight - timedelta(days=2))
    selected = chosen_runs(SLOT, (TOMORROW,), too_old, fallback, gate)
    assert len(selected) == 1
    assert selected[0].initialised_at == (gate if chosen == 1 else fallback).initialised_at
    assert chosen_runs(SLOT, (TOMORROW,), too_old) == ()


def test_a_closing_learns_no_fixed_lead_day_whose_last_run_came_after_it() -> None:
    from pyracast.forecast_method.contract import Member, PlantFacts, Site
    from pyracast.method_forecasts.assemble import select_weather
    from pyracast.method_forecasts.gate import Closing

    midnight = datetime.combine(TODAY, datetime.min.time(), UTC)
    days = [midnight - timedelta(days=offset) for offset in (2, 1, 0)]
    rows = [weather(pk, first, kind="fixed_24h").summary for pk, first in enumerate(days, 1)]
    plant = PlantFacts(Site(39, 35, 1000), "Europe/Istanbul", (), ())
    closes = midnight + timedelta(hours=9, minutes=30)
    evening = midnight - timedelta(hours=6)

    def learnt(closing: Closing) -> list[int]:
        chosen = select_weather(
            plant, SLOT, TODAY - timedelta(days=1), rows, as_of=SLOT, closing=closing
        )
        return sorted(chosen.history_ids)

    assert learnt(Closing(closes)) == [1, 2, 3]
    assert learnt(Closing(closes, {(Member.ICON_GLOBAL, evening): closes})) == [1, 2]


def test_history_uses_the_gate_relation_and_retains_fixed_lead_gaps() -> None:
    from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
    from pyracast.method_forecasts.assemble import assemble_with_weather, history_digest

    midnight = datetime(2026, 11, 28, tzinfo=UTC)
    rows = (
        weather(1, midnight - timedelta(days=3)),
        weather(2, midnight - timedelta(days=2)),
        weather(3, midnight - timedelta(days=1), fetched=SLOT + timedelta(seconds=1)),
        weather(4, midnight - timedelta(days=5), kind="fixed_24h"),
        weather(5, midnight - timedelta(days=4), kind="fixed_24h", missing=("ghi", 12)),
    )
    history_start = date(2026, 11, 24)
    plant = PlantFacts(
        Site(39, 35, 1000), "Europe/Istanbul", (DatedFacts(history_start, 92, 70),), ()
    )
    result, _ = assemble_with_weather(plant, SLOT, history_start, rows, (), as_of=SLOT)
    selected = {run.day: run for run in result.history}
    fixed = selected[history_start]
    assert fixed.kind == "fixed_24h"
    assert fixed.hours[:3] == rows[3].hours[21:]
    assert fixed.hours[3:] == rows[4].hours[:21]
    assert fixed.hours[15].ghi_wm2 is None
    assert selected[TODAY - timedelta(days=2)].initialised_at == rows[0].initialised_at
    assert selected[TODAY].initialised_at == rows[1].initialised_at
    reordered, _ = assemble_with_weather(
        plant, SLOT, history_start, tuple(reversed(rows)), (), as_of=SLOT
    )
    assert history_digest(result.history) == history_digest(reordered.history)
    assert result == reordered
    same_day, _ = assemble_with_weather(
        plant, SLOT, history_start, rows, (), as_of=SLOT, target_days=(TODAY,)
    )
    assert same_day.history == tuple(run for run in result.history if run.day < TODAY)


def test_local_days_follow_clock_changes_and_require_whole_utc_hours() -> None:
    from pyracast.method_forecasts.assemble import hours_on

    assert len(hours_on(date(2026, 3, 29), "Europe/Berlin")) == 23
    assert len(hours_on(date(2026, 10, 25), "Europe/Berlin")) == 25
    with pytest.raises(ValueError, match="whole-hour UTC offsets"):
        hours_on(TOMORROW, "Asia/Kathmandu")


@pytest.mark.parametrize(("missing_hour", "uses_gate"), [(24, True), (36, False)])
def test_history_keeps_night_gaps_and_uses_earlier_runs_for_daylight_gaps(
    missing_hour: int, uses_gate: bool
) -> None:
    from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
    from pyracast.method_forecasts.assemble import assemble_with_weather

    midnight = datetime.combine(TODAY, datetime.min.time(), UTC)
    gate = weather(1, midnight - timedelta(days=1), missing=("ghi", missing_hour))
    fallback = weather(2, midnight - timedelta(days=2))
    plant = PlantFacts(Site(39, 35, 1000), "UTC", (DatedFacts(TODAY, 92, 70),), ())

    inputs, _ = assemble_with_weather(plant, SLOT, TODAY, (gate, fallback), (), as_of=SLOT)
    (run,) = inputs.history

    chosen = gate if uses_gate else fallback
    start = (midnight - chosen.hours[0].start) // timedelta(hours=1)
    assert run.initialised_at == chosen.initialised_at
    assert run.hours == chosen.hours[start : start + 24]


def test_input_digests_preserve_the_canonical_weather_and_meter_values() -> None:
    from pyracast.forecast_method.contract import MemberRun, MeterHour
    from pyracast.method_forecasts.assemble import canonical_json, history_digest, meter_digest

    named = weather(1, SLOT.replace(minute=0), missing=("ghi", 12))
    fixed = weather(2, SLOT.replace(minute=0) - timedelta(days=1), kind="fixed_24h")
    history = tuple(
        MemberRun(
            row.member, row.hours[0].start.date(), row.initialised_at, row.kind, row.hours[:24]
        )
        for row in (fixed, named)
    )
    meter = (MeterHour(fixed.hours[0].start, 0.0), MeterHour(named.hours[0].start, 1.25))

    assert (
        history_digest(history)
        == hashlib.sha256(canonical_json([asdict(run) for run in history]).encode()).hexdigest()
    )
    assert (
        meter_digest(meter)
        == hashlib.sha256(canonical_json([asdict(hour) for hour in meter]).encode()).hexdigest()
    )


def test_canonical_json_rejects_unsupported_values() -> None:
    from pyracast.method_forecasts.assemble import canonical_json

    with pytest.raises(TypeError, match="object"):
        canonical_json({"unexpected": object()})


@pytest.mark.django_db(transaction=True)
def test_prepare_reads_every_held_version_at_the_cutoff_and_replays_recorded_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series
    from pyracast.method_forecasts.inputs import WeatherSite, prepare
    from pyracast.method_forecasts.runtime import plant_facts
    from pyracast.openmeteo.access import Mode, access_for
    from pyracast.openmeteo.fetch import fetch_run
    from pyracast.openmeteo.series import HourWindow, Model
    from tests.support.hosted_weather import POINT, recorded_history
    from tests.support.method_issues import enroll, neutral_plant

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    site = WeatherSite(
        plant_facts(system.region, facts),
        facts,
        capacity_of(facts.plant),
        SLOT,
        Mode.FREE,
        "net_export",
    )
    model = Model.ICON_GLOBAL
    run = SLOT.replace(hour=0, minute=0)
    hour = timedelta(hours=1)
    window = HourWindow(run, run + 72 * hour)
    item = HistoryItem(model, "single_run", run, window)
    for version, fetched in enumerate((SLOT - hour, SLOT), 1):

        def acquired_at(at: datetime = fetched) -> datetime:
            return at

        series = fetch_run(
            access_for("", production=False),
            model,
            POINT,
            run,
            window,
            now=acquired_at,
            transport=httpx.MockTransport(recorded_history),
        )
        if version == 1:
            assert store_series(item, series, POINT, clock=acquired_at) == "stored"
        else:
            assert store_series(item, series, POINT, version=version, clock=acquired_at) == "stored"
    first, second = HostedRun.objects.order_by("version")

    def selected(as_of: datetime, ids: list[int] | None = None) -> int:
        prepared = prepare(site, as_of, {}, weather_ids=ids)
        ids_read = prepared.manifest["weather_ids"]
        assert isinstance(ids_read, list)
        expected = [first.pk] if as_of < SLOT or ids is not None else [first.pk, second.pk]
        assert ids_read == expected
        pk = prepared.target_runs[TOMORROW.isoformat()][model.value]["id"]
        assert isinstance(pk, int)
        return pk

    assert selected(run + 6 * hour) == first.pk
    assert selected(run + 7 * hour) == second.pk
    assert selected(run + 7 * hour, [first.pk]) == first.pk


@pytest.mark.django_db(transaction=True)
def test_prepare_declares_the_tracker_from_the_first_capacity_row_and_keeps_the_manifest(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.forecast_method.contract import DatedLayout
    from pyracast.forecast_method.method import DEFAULT_TRACKER
    from tests.support.forecast_replay import (
        FIRST,
        HOUR,
        local_hour,
        prepare_recorded_issue,
        replay_plant,
    )
    from tests.support.method_issues import FACTS, LIVE_SLOT

    replay = replay_plant(monkeypatch, settings)
    outage_day = date(2026, 11, 26)
    replay.outage(
        local_hour(outage_day, 0),
        None,
        recorded_at=LIVE_SLOT - HOUR,
        effect="reduced_capacity",
        panels_mw=80,
    )
    replay.register()
    for day in (outage_day - timedelta(days=1), outage_day):
        replay.meters(day, kind="realtime_generation", value="20")
    replay.morning()
    issue = replay.issue_on(FIRST)

    prepared = prepare_recorded_issue(issue)

    plant = prepared.inputs.plant
    first_row, second_row = FACTS
    assert [fact.first_day for fact in plant.facts_by_date] == [
        first_row.first_day,
        outage_day,
        second_row.first_day,
    ]
    assert plant.layouts_by_date == (DatedLayout(first_row.first_day, (DEFAULT_TRACKER,)),)
    from pyracast.plants.measurement_policy import MEASUREMENT_POLICY

    assert set(prepared.manifest) == {
        "as_of",
        "site",
        "history_sha256",
        "weather_ids",
        "meter_sha256",
        "meter_snapshot_ids",
        "stood_hours",
        "meter_evidence_id_cutoff",
        "incident_revision_ids",
        "facts_sha256",
        "layout_sha256",
        "provider_outcomes",
        "measurement_selection_policy",
        "meter_policy",
        "target_days",
    }
    from pyracast.metering.models import EpiasMeterEvidence

    evidence = EpiasMeterEvidence.objects.get(connection=replay.connection)
    assert (
        prepared.manifest["meter_evidence_id_cutoff"]
        == issue.inputs["meter_evidence_id_cutoff"]
        == evidence.pk
    )
    assert prepared.manifest["measurement_selection_policy"] == MEASUREMENT_POLICY
    for key in ("history_sha256", "meter_sha256", "facts_sha256", "layout_sha256"):
        assert prepared.manifest[key] == issue.inputs[key]


@pytest.mark.django_db(transaction=True)
def test_prepare_builds_dated_layouts_from_stored_arrays_and_merges_equal_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.forecast_method.contract import (
        DatedLayout,
        FixedMount,
        PanelArray,
        SingleAxisMount,
    )
    from pyracast.forecast_method.method import DEFAULT_TRACKER
    from pyracast.method_forecasts.inputs import WeatherSite, prepare
    from pyracast.method_forecasts.runtime import plant_facts
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.capacity import CapacityArray, Row, record_capacity
    from pyracast.plants.models import (
        ArrayPlacement,
        CapacityOrigin,
        MountKind,
        ThermalClass,
    )
    from tests.support.method_issues import HISTORY_FROM, TRACKING_ARRAYS, enroll, neutral_plant

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)

    tracker_rows = (
        Row(1, HISTORY_FROM, 70.0, 90.0, arrays=TRACKING_ARRAYS),
        Row(2, date(2026, 4, 1), 74.0, 96.0, arrays=TRACKING_ARRAYS),
        Row(3, date(2026, 10, 1), 76.0, 100.0, arrays=TRACKING_ARRAYS),
    )
    tracker_capacity = record_capacity(
        plant,
        tracker_rows,
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=SLOT - timedelta(days=3),
        revision=capacity_of(plant).revision + 1,
    )
    prepared_tracker = prepare(
        WeatherSite(
            plant_facts(system.region, facts),
            facts,
            tracker_capacity,
            SLOT,
            Mode.FREE,
            measurement_basis="net_export",
        ),
        SLOT,
        {},
    )
    assert prepared_tracker.inputs.plant.layouts_by_date == (
        DatedLayout(HISTORY_FROM, (DEFAULT_TRACKER,)),
    )

    # (b) 2 consecutive equal semi_integrated east-west roof rows + 3-face insulated/freestanding.
    ew_arrays = (
        CapacityArray(
            dc_share=Decimal("0.500000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=10.0,
            azimuth=90.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
        CapacityArray(
            dc_share=Decimal("0.500000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=10.0,
            azimuth=270.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
    )
    three_face_arrays = (
        CapacityArray(
            dc_share=Decimal("0.333334"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=12.0,
            azimuth=90.0,
            gamma_pdc=-0.0038,
            thermal_class=ThermalClass.INSULATED,
        ),
        CapacityArray(
            dc_share=Decimal("0.333333"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=12.0,
            azimuth=270.0,
            gamma_pdc=-0.0038,
            thermal_class=ThermalClass.INSULATED,
        ),
        CapacityArray(
            dc_share=Decimal("0.333333"),
            placement=ArrayPlacement.GROUND,
            mount=MountKind.FIXED,
            tilt=25.0,
            azimuth=180.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.FREESTANDING,
        ),
    )
    roof_rows = (
        Row(1, HISTORY_FROM, 12.0, 14.0, arrays=ew_arrays),
        Row(2, date(2026, 5, 1), 13.0, 15.0, arrays=ew_arrays),
        Row(3, date(2026, 9, 1), 18.0, 21.0, arrays=three_face_arrays),
    )
    roof_cap = record_capacity(
        plant,
        roof_rows,
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=SLOT - timedelta(days=2),
        revision=capacity_of(plant).revision + 1,
    )
    prepared_roof = prepare(
        WeatherSite(
            plant_facts(system.region, facts),
            facts,
            roof_cap,
            SLOT,
            Mode.FREE,
            measurement_basis="net_export",
        ),
        SLOT,
        {},
    )
    expected_roof = (
        DatedLayout(
            HISTORY_FROM,
            (
                PanelArray(0.5, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
                PanelArray(0.5, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
            ),
        ),
        DatedLayout(
            date(2026, 9, 1),
            (
                PanelArray(0.333334, FixedMount(12.0, 90.0), -0.0038, 15.0, 0.0),
                PanelArray(0.333333, FixedMount(12.0, 270.0), -0.0038, 15.0, 0.0),
                PanelArray(0.333333, FixedMount(25.0, 180.0), -0.0035, 29.0, 0.0),
            ),
        ),
    )
    assert prepared_roof.inputs.plant.layouts_by_date == expected_roof
    assert sum(
        array.dc_share for array in prepared_roof.inputs.plant.layouts_by_date[1].arrays
    ) == pytest.approx(1.0, abs=1e-12)

    # (c) Custom single-axis tracker preserves declared tracker geometry.
    custom_tracker = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.GROUND,
        mount=MountKind.SINGLE_AXIS,
        axis_azimuth=200.0,
        gcr=0.40,
        max_angle=60.0,
        backtrack=False,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.FREESTANDING,
    )
    custom_cap = record_capacity(
        plant,
        (Row(1, HISTORY_FROM, 50.0, 60.0, arrays=(custom_tracker,)),),
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=SLOT - timedelta(days=1),
        revision=capacity_of(plant).revision + 1,
    )
    prepared_custom = prepare(
        WeatherSite(
            plant_facts(system.region, facts),
            facts,
            custom_cap,
            SLOT,
            Mode.FREE,
            measurement_basis="net_export",
        ),
        SLOT,
        {},
    )
    assert prepared_custom.inputs.plant.layouts_by_date == (
        DatedLayout(
            HISTORY_FROM,
            (PanelArray(1.0, SingleAxisMount(200.0, 0.40, 60.0, False), -0.0038, 29.0, 0.0),),
        ),
    )
