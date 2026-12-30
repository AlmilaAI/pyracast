from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import EpiasPlant
from pyracast.forecast_method.contract import MeterHour, PlantFacts, Site
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.assemble import meter_digest
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.checking import meter_day_complete
from pyracast.method_forecasts.inputs import (
    WeatherSite,
    prepare,
    recorded_inputs_match,
)
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Correct, Row, assumed_array_for_mounting, capacity_rows
from pyracast.plants.measurement_policy import LEGACY_MEASUREMENT_POLICY
from pyracast.plants.measurements import (
    select_measurements,
    select_plant_meter,
    select_production_measurements,
)
from pyracast.plants.models import (
    FAILED_VERSIONS,
    MeasurementBasis,
    MethodIssueOrigin,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from tests.support.domain import System, plant_today
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.metering import FixtureClient, connect
from tests.support.method_issues import SLOT, capacity_of, enrol_capacity, enroll, neutral_plant
from tests.support.production_changes import provider
from tests.support.provisional_measurements import DAY, acquisition
from tests.support.retrospective import held_issue

pytestmark = pytest.mark.django_db(transaction=True)

HALF = timedelta(minutes=30)
HOUR = timedelta(hours=1)
PAIR_START = datetime(2026, 11, 27, 10, tzinfo=UTC)


def interval(
    configuration: PlantConfiguration,
    start: datetime,
    energy: float,
    *,
    source: str = "Meter file",
    quality: str = "valid",
    duration: timedelta = HALF,
) -> ProductionObservation:
    return ProductionObservation.objects.create(
        plant_id=configuration.plant_id,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=start,
        ends_at=start + duration,
        energy_mwh=energy,
        quality=quality,
        source=source,
        recorded_by_id=configuration.created_by_id,
    )


@pytest.fixture
def method_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, PlantConfiguration, WeatherSite]:
    system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    facts = enroll(system, plant, monkeypatch)
    capacity = capacity_of(plant)
    site = PlantFacts(Site(39, 35, 1000), configuration.timezone, (), ())
    return (
        system,
        configuration,
        WeatherSite(site, facts, capacity, SLOT, Mode.PAID, configuration.measurement_basis),
    )


@pytest.mark.parametrize(
    ("second_source", "aggregate_source"),
    [("Meter file", "Meter file"), ("Operator correction", "multiple_manual")],
    ids=["common-source", "mixed-sources"],
)
def test_two_valid_half_hours_form_one_hour_without_synthetic_observation_identity(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
    second_source: str,
    aggregate_source: str,
) -> None:
    _, configuration, _ = method_meter
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=2))
    first = interval(configuration, PAIR_START, 0)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    second = interval(configuration, PAIR_START + HALF, 1.25, source=second_source)
    day = PAIR_START.date()
    production = production_history(
        configuration.plant, start_date=day, end_date=day, native_intervals=True
    )
    native = [row for row in production["intervals"] if row["revision_id"] is not None]
    assert [(row["observation"]["id"], row["can_edit"]) for row in native] == [
        (first.pk, True),
        (second.pk, True),
    ]

    rows, dropped = select_plant_meter(configuration.plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert dropped == 0
    assert len(rows) == 1
    row = rows[0]
    assert (row.starts_at, row.ends_at, row.energy_mwh) == (PAIR_START, PAIR_START + HOUR, 1.25)
    assert (row.quality, row.source, row.pk, row.recorded_at) == (
        "valid",
        aggregate_source,
        None,
        second.created_at,
    )


@pytest.mark.parametrize(
    ("offset", "first_quality", "second_quality", "energy"),
    [
        (0, "outage", "valid", 1.25),
        (0, "valid", "outage", 1.25),
        (0, "invalid", "valid", 1.25),
        (5, "valid", "valid", 1.25),
    ],
    ids=["first-outage", "second-outage", "invalid", "misaligned"],
)
def test_unusable_half_hour_pairs_withhold_both_native_rows(
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
    offset: int,
    first_quality: str,
    second_quality: str,
    energy: float,
) -> None:
    _, configuration, _ = method_meter
    start = PAIR_START + timedelta(minutes=offset)
    interval(configuration, start, energy, quality=first_quality)
    interval(configuration, start + HALF, energy, quality=second_quality)

    assert select_plant_meter(configuration.plant, PAIR_START, PAIR_START + 2 * HOUR, SLOT) == (
        [],
        2,
    )


def test_a_half_hour_recorded_after_the_cutoff_cannot_complete_its_pair(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    _, configuration, _ = method_meter
    interval(configuration, PAIR_START, 0)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + HALF)
    interval(configuration, PAIR_START + HALF, 1.25)

    assert select_plant_meter(configuration.plant, PAIR_START, PAIR_START + HOUR, SLOT) == ([], 1)
    rows, dropped = select_plant_meter(
        configuration.plant, PAIR_START, PAIR_START + HOUR, SLOT + HOUR
    )
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(PAIR_START, 1.25)]
    assert dropped == 0


def test_half_hours_from_separate_configurations_cannot_form_a_pair(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    system, old, _ = method_meter
    interval(old, PAIR_START, 0)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HALF)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        old.plant_id,
        PlantParameters(
            name=old.plant.name, production_start=old.production_start - timedelta(days=1)
        ),
    )
    newer = plant.current_configuration
    assert newer is not None
    assert newer.pk != old.pk
    interval(newer, PAIR_START + HALF, 1.25)

    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(PAIR_START, 1.25)]
    assert dropped == 0
    assert select_plant_meter(
        plant, PAIR_START, PAIR_START + HOUR, SLOT, policy=LEGACY_MEASUREMENT_POLICY
    ) == ([], 2)

    # First connection updates `newer` in place to code run 1; under v3 both pre-meter
    # half-hours on the same basis still pair, while v2 preserves per-configuration isolation.
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    connect(plant, system.admin)
    old.refresh_from_db()
    newer.refresh_from_db()
    assert old.code_run == 0
    assert newer.code_run == 1

    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(PAIR_START, 1.25)]
    assert dropped == 0
    assert select_plant_meter(
        plant, PAIR_START, PAIR_START + HOUR, SLOT, policy=LEGACY_MEASUREMENT_POLICY
    ) == ([], 2)

    # Adding another technical configuration in code run 1 still pairs once under v3.
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=10))
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        old.plant_id,
        PlantParameters(
            name=old.plant.name, production_start=newer.production_start - timedelta(days=1)
        ),
    )
    third = plant.current_configuration
    assert third is not None
    assert third.code_run == 1
    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(PAIR_START, 1.25)]
    assert dropped == 0
    assert select_plant_meter(
        plant, PAIR_START, PAIR_START + HOUR, SLOT, policy=LEGACY_MEASUREMENT_POLICY
    ) == ([], 2)

    selected, _ = select_measurements(third, PAIR_START, PAIR_START + HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in selected] == [
        (PAIR_START, 0),
        (PAIR_START + HALF, 1.25),
    ]


def test_pre_meter_entries_on_an_earlier_configuration_hide_post_connect_provider_hours(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    system, old, _ = method_meter
    interval(old, PAIR_START, 1.0)
    interval(old, PAIR_START + HALF, 2.0)
    interval(old, PAIR_START + HOUR, 0.5)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HALF)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        old.plant_id,
        PlantParameters(
            name=old.plant.name, production_start=old.production_start - timedelta(days=1)
        ),
    )
    newer = plant.current_configuration
    assert newer is not None
    provider = EpiasPlant(2, "40X000000000001R", "Solar plant", "Solar")

    class ProviderClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (provider,)

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    conn = connect(plant, system.admin, ProviderClient(), identity=provider)
    newer.refresh_from_db()
    assert newer.code_run == 1
    acquisition((newer, conn), day=PAIR_START.date())

    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + 3 * HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (PAIR_START, 3.0),
        (PAIR_START + 2 * HOUR, 26.0),
    ]
    assert dropped == 1

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=10))
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        old.plant_id,
        PlantParameters(
            name=old.plant.name, production_start=newer.production_start - timedelta(days=1)
        ),
    )
    rows_after_revise, dropped_after_revise = select_plant_meter(
        plant, PAIR_START, PAIR_START + 3 * HOUR, SLOT
    )
    assert [(row.starts_at, row.energy_mwh) for row in rows_after_revise] == [
        (PAIR_START, 3.0),
        (PAIR_START + 2 * HOUR, 26.0),
    ]
    assert dropped_after_revise == 1


def test_active_run_entry_on_older_configuration_does_not_hide_newer_meter_reading(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    system, initial, site = method_meter
    interval(initial, PAIR_START + HOUR, 3.0, duration=HOUR)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=30))
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        initial.plant_id,
        PlantParameters(
            name=initial.plant.name,
            production_start=initial.production_start,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    ac_config = plant.current_configuration
    assert ac_config is not None
    provider = EpiasPlant(2, "40X000000000001R", "Solar plant", "Solar")

    class ProviderClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (provider,)

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=20))
    conn = connect(plant, system.admin, ProviderClient(), identity=provider)
    ac_config.refresh_from_db()
    assert ac_config.code_run == 1

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    old_entry = interval(ac_config, PAIR_START, 5.0, duration=HOUR)
    assert old_entry.code_run == 1

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=10))
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        initial.plant_id,
        PlantParameters(
            name=initial.plant.name,
            production_start=initial.production_start,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
    )
    net_config = plant.current_configuration
    assert net_config is not None
    assert net_config.code_run == 1
    assert net_config.measurement_basis == MeasurementBasis.NET_EXPORT

    from pyracast.method_forecasts.inputs import SharedWork, meter_window

    work = SharedWork()
    window = meter_window(site, SLOT)
    basis = MeasurementBasis.NET_EXPORT
    _, _, empty = work.select_meter((), window, measurement_basis=basis)
    assert empty.paired is None
    _, _, evidence = work.select_meter(
        (initial, ac_config, net_config), window, measurement_basis=basis
    )
    assert evidence.paired is not None
    assert evidence.paired.configurations == {net_config.pk}

    values: list[str | None] = [None] * 24
    values[13] = "4"
    values[14] = "4"
    snapshot = acquisition((net_config, conn), day=PAIR_START.date(), values=values)

    production = select_production_measurements(
        plant, net_config, PAIR_START, PAIR_START + 2 * HOUR, SLOT
    )
    assert [(row.starts_at, row.energy_mwh) for row in production.selection.effective] == [
        (PAIR_START, 4.0),
        (PAIR_START + HOUR, 3.0),
    ]

    expected_meter = (
        MeterHour(PAIR_START, 4.0),
        MeterHour(PAIR_START + HOUR, 3.0),
    )
    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + 2 * HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (PAIR_START, 4.0),
        (PAIR_START + HOUR, 3.0),
    ]
    assert dropped == 0

    prepared = prepare(site, SLOT, {}, meter_known_by=SLOT)
    assert prepared.inputs.meter == expected_meter
    assert prepared.manifest["meter_snapshot_ids"] == [snapshot.pk]

    site.facts.plant.refresh_from_db()
    issue_day = prepared.inputs.target_days[0]
    issue = held_issue(
        site.facts,
        day=issue_day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        cutoff_at=SLOT,
        inputs=prepared.manifest
        | {
            "meter_sha256": meter_digest(expected_meter),
            "meter_snapshot_ids": [snapshot.pk],
            "target_runs": prepared.target_runs[issue_day.isoformat()],
        },
    )
    assert issue.configuration_id == net_config.pk
    replay = prepare_recorded_issue(issue)
    assert replay.inputs.meter == expected_meter
    assert replay.manifest["meter_snapshot_ids"] == [snapshot.pk]
    assert recorded_inputs_match(issue, replay)


@pytest.mark.parametrize(
    ("effect", "dropped", "dc_mw"),
    [
        ("unknown", 0, 92),
        ("plant_stopped", 2, 92),
        ("grid_limit", 2, 92),
        ("reduced_capacity", 0, 46),
        ("stations_out", 0, 92 * 27 / 28),
    ],
    ids=[
        "unknown-effect-kept",
        "stop-withheld",
        "positive-export-under-limit-withheld",
        "panels-kept-and-scaled",
        "stations-kept-and-scaled",
    ],
)
def test_stops_and_grid_limits_withhold_their_method_hours(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
    effect: str,
    dropped: int,
    dc_mw: float,
) -> None:
    system, configuration, site = method_meter
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    interval(configuration, PAIR_START, 0)
    interval(configuration, PAIR_START + HALF, 1.25)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, configuration.plant_id)
    for row in capacity_rows(capacity_of(configuration.plant)):
        capacity = capacity_of(configuration.plant)
        save_capacity(*scope, capacity.revision, Correct(replace(row, inverter_station_count=28)))
    whole_day = effect in ("reduced_capacity", "stations_out")
    day_start, day_end = local_day_bounds(PAIR_START.date(), configuration.timezone)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        configuration.plant_id,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=day_start if whole_day else PAIR_START + HALF,
        ends_at=day_end if whole_day else PAIR_START + HOUR,
        effect=effect,
        stations_out=[5] if effect == "stations_out" else [],
        available_dc_mw=46 if effect == "reduced_capacity" else None,
        grid_limit_mw=25 if effect == "grid_limit" else None,
    )

    rows, discarded = select_plant_meter(configuration.plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert discarded == dropped
    assert [(row.starts_at, row.energy_mwh) for row in rows] == (
        [] if dropped else [(PAIR_START, 1.25)]
    )
    facts = prepare(replace(site, capacity=capacity_of(configuration.plant)), SLOT, {})
    in_force = [
        fact for fact in facts.inputs.plant.facts_by_date if fact.first_day <= PAIR_START.date()
    ]
    assert in_force[-1].dc_mw == pytest.approx(dc_mw)


@pytest.mark.parametrize(
    ("quality", "minute", "duration", "retained", "dropped"),
    [
        ("curtailed", 0, HOUR, (0, 2, 3), 0),
        ("invalid", 0, HOUR, (0, 2, 3), 0),
        ("valid", 30, HOUR, (0, 3), 1),
        ("valid", 30, HALF, (0, 2, 3), 1),
    ],
)
def test_a_newer_configuration_replaces_overlapping_meter_even_without_valid_hours(
    monkeypatch: pytest.MonkeyPatch,
    quality: str,
    minute: int,
    duration: timedelta,
    retained: tuple[int, ...],
    dropped: int,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    old = plant.current_configuration
    assert old is not None
    connection = provider(system, plant)
    acquisition((old, connection), values=["26"] * 4 + [None] * 20)
    newer = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=plant,
        region=system.region,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        revision=old.revision + 1,
        created_by=system.member,
    )
    start, end = local_day_bounds(DAY, system.region.timezone)
    correction_start = start + timedelta(hours=1, minutes=minute)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=newer,
        measurement_basis=newer.measurement_basis,
        starts_at=correction_start,
        ends_at=correction_start + duration,
        energy_mwh=5,
        quality=quality,
        source="meter correction",
        recorded_by=system.member,
    )

    rows, discarded = select_plant_meter(plant, start, end, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (start + timedelta(hours=index), 26) for index in retained
    ]
    assert discarded == dropped


def test_method_inputs_and_readiness_use_complete_native_half_hours(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    _, configuration, site = method_meter
    yesterday = SLOT.astimezone(ZoneInfo(site.plant.timezone)).date() - timedelta(days=1)
    start, end = local_day_bounds(yesterday, site.plant.timezone)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    hours = tuple((start + index * HOUR).astimezone(UTC) for index in range((end - start) // HOUR))
    for hour in hours:
        interval(configuration, hour, 0)
        interval(configuration, hour + HALF, 1.25)

    prepared = prepare(site, SLOT, {})
    assert prepared.inputs.meter == tuple(MeterHour(hour, 1.25) for hour in hours)
    assert prepared.dropped_meter == 0
    assert meter_day_complete(site)


def test_start_date_readiness_uses_the_configuration_visible_at_the_slot(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    system, old, site = method_meter
    assert not meter_day_complete(replace(site, slot=old.created_at - timedelta(microseconds=1)))
    today = SLOT.astimezone(ZoneInfo(site.plant.timezone)).date()
    yesterday = today - timedelta(days=1)
    start, end = local_day_bounds(yesterday, site.plant.timezone)
    historical = replace(site, slot=SLOT - timedelta(minutes=2))
    monkeypatch.setattr(timezone, "now", lambda: historical.slot - timedelta(minutes=1))
    for index in range((end - start) // HOUR):
        interval(old, start + index * HOUR, 1.25, duration=HOUR)
    assert meter_day_complete(historical)

    prepared = prepare(historical, historical.slot, {}, meter_known_by=historical.slot)
    assert prepared.inputs.meter
    issue_day = prepared.inputs.target_days[0]
    issue = held_issue(
        site.facts,
        day=issue_day,
        slot=historical.slot,
        origin=MethodIssueOrigin.LIVE,
        issued_at=historical.slot,
        cutoff_at=historical.slot,
        inputs=prepared.manifest | {"target_runs": prepared.target_runs[issue_day.isoformat()]},
    )
    edited_at = SLOT - timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: edited_at)
    capacity = enrol_capacity(old.plant, system.admin, edited_at, (Row(1, today, 100, 130),))
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        old.plant_id,
        PlantParameters(name=old.plant.name, production_start=today),
    )
    assert revised.current_configuration_id != old.pk
    replay = prepare_recorded_issue(issue)
    assert replay.inputs.meter == prepared.inputs.meter
    assert issue.capacity_id == historical.capacity.pk
    assert recorded_inputs_match(issue, replay)
    assert meter_day_complete(historical)

    live = replace(site, capacity=capacity)
    assert prepare(live, SLOT, {}).inputs.meter == ()
    assert not meter_day_complete(live)


def test_recorded_issue_keeps_whole_hour_meter_selection_when_native_half_hours_exist(
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    _, configuration, site = method_meter
    whole_hour = PAIR_START - HOUR
    interval(configuration, whole_hour, 4, duration=HOUR)
    interval(configuration, PAIR_START, 0)
    interval(configuration, PAIR_START + HALF, 1.25)
    prepared = prepare(site, SLOT, {}, meter_known_by=SLOT)
    issue_day = prepared.inputs.target_days[0]
    expected = (MeterHour(whole_hour, 4.0),)
    manifest = {key: value for key, value in prepared.manifest.items() if key != "meter_policy"}
    issue = held_issue(
        site.facts,
        day=issue_day,
        slot=SLOT,
        issued_at=SLOT,
        cutoff_at=SLOT,
        inputs=manifest
        | {
            "meter_sha256": meter_digest(expected),
            "target_runs": prepared.target_runs[issue_day.isoformat()],
        },
    )

    replay = prepare_recorded_issue(issue)
    assert replay.inputs.meter == expected
    assert replay.dropped_meter == 2
    assert "meter_policy" not in replay.manifest
    assert recorded_inputs_match(issue, replay)


def test_meter_selection_uses_the_production_and_outages_known_at_the_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    system, plant = neutral_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    old = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    connection = provider(system, plant)
    start, end = local_day_bounds(DAY, system.region.timezone)

    def hour(index: int) -> datetime:
        return start + timedelta(hours=index)

    acquisition((old, connection), values=["26"] * 8 + [None] * 16)
    acquisition(
        (old, connection),
        minute=1,
        values=["99"] * 24,
        collected_at=SLOT + timedelta(minutes=1),
        available_at=SLOT + timedelta(minutes=2),
    )
    newer = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=plant,
        region=system.region,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        revision=old.revision + 1,
        created_by=system.member,
    )

    def observation(index: int, energy: float, quality: str = "valid", minutes: int = 60) -> None:
        ProductionObservation.objects.create(
            plant=plant,
            configuration=newer,
            measurement_basis=newer.measurement_basis,
            starts_at=hour(index),
            ends_at=hour(index) + timedelta(minutes=minutes),
            energy_mwh=energy,
            quality=quality,
            source="meter correction",
            recorded_by=system.member,
        )

    observation(0, 42)
    for index, quality in ((9, "curtailed"), (10, "invalid")):
        observation(index, 5, quality)
    observation(11, 3, minutes=30)
    for index, recorded in ((1, SLOT - timedelta(hours=1)), (2, SLOT + timedelta(hours=1))):
        monkeypatch.setattr(timezone, "now", lambda moment=recorded: moment)
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="grid",
            title="Grid stopped",
            notes="",
            starts_at=hour(index),
            ends_at=hour(index + 1),
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
    observation(12, 70)

    rows, dropped = select_plant_meter(plant, start, end, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (hour(0), 42),
        *((hour(index), 26) for index in range(2, 8)),
    ]
    assert dropped == 1
    assert select_plant_meter(plant, start, end, start) == ([], 0)
    assert select_plant_meter(plant, start, end, start - timedelta(days=365)) == ([], 0)


@pytest.fixture
def meter_day(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, PlantConfiguration, datetime, datetime]:
    system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = provider(system, plant)
    acquisition((configuration, connection), values=["26"] * 8 + [None] * 16)
    start, end = local_day_bounds(DAY, system.region.timezone)
    return system, configuration, start, end


@pytest.fixture(
    params=[
        pytest.param(
            (
                (
                    (1, 2, "unknown"),
                    (3, 4, "plant_stopped"),
                    (4, 5, "plant_stopped"),
                    (5, 6, "plant_stopped"),
                    (6, 7, "plant_stopped"),
                ),
                (0, 1, 2, 7),
                (1, 3, 4, 5, 6),
            ),
            id="closed-outages",
        ),
        pytest.param(
            (((1, None, "unknown"),), tuple(range(8)), tuple(range(1, 8))), id="open-unknown"
        ),
        pytest.param((((1, None, "plant_stopped"),), (0,), tuple(range(1, 8))), id="open-stop"),
        pytest.param(
            (((1, 1.5, "unknown"), (1.5, 2, "plant_stopped")), (0, 2, 3, 4, 5, 6, 7), (1,)),
            id="touching-in-one-hour",
        ),
    ],
)
def outage_meter(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    meter_day: tuple[System, PlantConfiguration, datetime, datetime],
) -> tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]]:
    records, training_hours, outage_hours = request.param
    system, configuration, start, end = meter_day
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=1))
    for first, last, effect in records:
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            configuration.plant_id,
            kind="grid",
            title="Grid outage",
            notes="",
            starts_at=start + timedelta(hours=first),
            ends_at=None if last is None else start + timedelta(hours=last),
            effect=effect,
            stations_out=[],
            available_dc_mw=None,
        )
    return configuration, start, end, training_hours, outage_hours


def test_training_keeps_meter_under_outages_with_unknown_remaining_capacity(
    outage_meter: tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]],
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    configuration, start, end, training_hours, _ = outage_meter
    rows, dropped = select_plant_meter(configuration.plant, start, end, SLOT)

    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (start + timedelta(hours=index), 26) for index in training_hours
    ]
    assert dropped == 0


def test_measurement_readers_label_every_recorded_outage(
    outage_meter: tuple[PlantConfiguration, datetime, datetime, tuple[int, ...], tuple[int, ...]],
) -> None:
    from pyracast.plants.measurements import select_measurements, select_production_measurements

    configuration, start, end, _, outage_hours = outage_meter
    measured, _ = select_measurements(configuration, start, end, SLOT)
    production = select_production_measurements(
        configuration.plant, configuration, start, end, SLOT
    )
    expected = [
        (start + timedelta(hours=index), "outage" if index in outage_hours else "valid")
        for index in range(8)
    ]

    assert [(row.starts_at, row.quality) for row in measured] == expected
    assert [(row.starts_at, row.quality) for row in production.selection.effective] == expected


def test_editing_a_stop_to_unknown_before_the_slot_restores_its_training_hour(
    monkeypatch: pytest.MonkeyPatch,
    meter_day: tuple[System, PlantConfiguration, datetime, datetime],
) -> None:
    from pyracast.plants.measurements import (
        select_measurements,
        select_plant_meter,
        select_production_measurements,
    )

    system, configuration, start, end = meter_day
    plant = configuration.plant
    outage_start = start + timedelta(hours=1)
    outage_end = start + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=2))
    incident = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=1))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )

    rows, dropped = select_plant_meter(plant, start, end, SLOT)
    hours = [start + timedelta(hours=index) for index in range(8)]
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(hour, 26) for hour in hours]
    assert dropped == 0

    measured, _ = select_measurements(configuration, start, end, SLOT)
    production = select_production_measurements(plant, configuration, start, end, SLOT)
    expected = [(hour, "outage" if hour == outage_start else "valid") for hour in hours]
    assert [(row.starts_at, row.quality) for row in measured] == expected
    assert [(row.starts_at, row.quality) for row in production.selection.effective] == expected


def test_select_plant_meter_asks_no_more_for_a_plant_with_many_configurations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.accounts.authorization import Member
    from pyracast.epias import EpiasPlant
    from pyracast.plants.models import PlantConfiguration
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.metering import FixtureClient, connect
    from tests.support.plant_operations import make_plant

    run_one = EpiasPlant(101, "40W0000000000014", "Run One", "Solar")
    run_two = EpiasPlant(202, "40W000000000123R", "Run Two", "Solar")

    class TwoRunClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (run_one, run_two)

    client = TwoRunClient()
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    system, plant = make_plant(monkeypatch, label="t8-meter-queries")
    connect(plant, system.admin, client, identity=run_one)
    plant.refresh_from_db()
    cfg = plant.current_configuration
    assert cfg is not None
    start, end = local_day_bounds(DAY, cfg.timezone)

    def count_queries() -> int:
        with CaptureQueriesContext(connection) as queries:
            select_plant_meter(plant, start, end, SLOT)
        return len(queries.captured_queries)

    one_configuration = count_queries()

    # Add four technical revisions sharing the same positive code run.
    for _ in range(4):
        plant.refresh_from_db()
        current = plant.current_configuration
        assert current is not None
        params = PlantParameters.of(plant.name, current)
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                name=params.name,
                production_start=params.production_start - timedelta(days=1),
                measurement_basis=params.measurement_basis,
            ),
            expected_revision=plant.parameters_revision,
        )
    assert PlantConfiguration.objects.filter(plant=plant, code_run=1).count() == 5

    assert count_queries() == one_configuration

    # Switch to a second code run and revise again so configurations span two positive runs.
    connect(plant, system.admin, client, identity=run_two)
    plant.refresh_from_db()
    current = plant.current_configuration
    assert current is not None
    params = PlantParameters.of(plant.name, current)
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=params.name,
            production_start=params.production_start - timedelta(days=1),
            measurement_basis=params.measurement_basis,
        ),
        expected_revision=plant.parameters_revision,
    )
    assert PlantConfiguration.objects.filter(plant=plant).count() == 7

    assert count_queries() == one_configuration


def test_issued_meter_values_survive_a_code_change_at_the_same_instant(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from pyracast.metering.models import EpiasMeterEvidence
    from tests.support.meter_periods import OTHER_CODE, Meter, attach, job_for, snapshot_of

    system, config, site = method_meter
    plant = config.plant
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    interval(config, PAIR_START, 1, duration=HOUR)
    first = attach(monkeypatch, plant, system.admin, SLOT - HALF, Meter(11, 21))
    config.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    interval(config, PAIR_START + HOUR, 2, duration=HOUR)
    metered = PAIR_START + 2 * HOUR
    reading = {
        "period_start": metered.isoformat(),
        "period_end": (metered + HOUR).isoformat(),
        "total_mwh": "3",
    }
    day = metered.date()
    job = job_for(first, config, "realtime_generation", day, SLOT - HALF, status="succeeded")
    snapshot_of(job, day, SLOT - HALF, readings=[reading])
    prepared = prepare(site, SLOT, {}, meter_known_by=SLOT)
    cutoff = EpiasMeterEvidence.objects.get(connection=first).pk
    assert prepared.manifest["meter_evidence_id_cutoff"] == cutoff
    entered = (MeterHour(PAIR_START, 1.0), MeterHour(PAIR_START + HOUR, 2.0))
    expected = (*entered, MeterHour(metered, 3.0))
    assert prepared.inputs.meter == expected
    day = prepared.inputs.target_days[0]
    site.facts.plant.refresh_from_db()
    issued = held_issue(
        site.facts,
        day=day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        cutoff_at=SLOT,
        inputs=prepared.manifest | {"target_runs": prepared.target_runs[day.isoformat()]},
    )
    attach(monkeypatch, plant, system.admin, SLOT, Meter(12, code=OTHER_CODE))
    assert prepare(site, SLOT, {}, meter_known_by=SLOT).inputs.meter == entered
    pinned = prepare(
        site,
        SLOT,
        {},
        meter_known_by=SLOT,
        meter_evidence_id_cutoff=cutoff,
    )
    assert pinned.inputs.meter == expected
    replay = prepare_recorded_issue(issued)
    assert replay.inputs.meter == expected
    assert recorded_inputs_match(issued, replay)


def test_a_code_switch_straddling_the_cutoff_keeps_the_last_known_run_on_replay(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from pyracast.metering.models import EpiasMeterEvidence
    from tests.support.meter_periods import OTHER_CODE, Meter, attach

    system, config, site = method_meter
    plant = config.plant
    link = attach(monkeypatch, plant, system.admin, SLOT - HOUR, Meter(11, 21))
    opening = EpiasMeterEvidence.objects.get(connection=link)
    config.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HALF)
    interval(config, PAIR_START, 2, duration=HOUR)
    after = SLOT + timedelta(microseconds=1)
    attach(monkeypatch, plant, system.admin, after, Meter(12, code=OTHER_CODE))
    saved = PlantConfiguration.objects.filter(plant=plant, code_run=2).update(created_at=SLOT)
    assert saved == 1
    site.facts.plant.refresh_from_db()

    prepared = prepare(site, after, {}, meter_known_by=SLOT)
    assert prepared.manifest["meter_evidence_id_cutoff"] == opening.pk
    day = prepared.inputs.target_days[0]
    issued = held_issue(
        site.facts,
        day=day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=after,
        cutoff_at=after,
        inputs=prepared.manifest | {"target_runs": prepared.target_runs[day.isoformat()]},
    )
    replay = prepare_recorded_issue(issued)
    assert replay.inputs.meter == (MeterHour(PAIR_START, 2.0),)
    assert prepared.inputs.meter == replay.inputs.meter
    assert recorded_inputs_match(issued, replay)


def _shifted_week(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> tuple[list[str | None], list[str | None]]:
    settled: list[str | None] = ["0"] * 8
    settled.extend(["2", "6", "7", "9", "10", "9", "7", "6", "2"])
    settled.extend(["0"] * 7)
    early: list[str | None] = [*settled[1:], "0"]
    for n in range(1, 8):
        day = DAY - timedelta(days=n)
        acquisition(source, day=day, values=early)
        acquisition(source, "settlement_injection", day=day, values=settled)
    acquisition(source, values=early)
    return early, settled


def _solar_only(site: WeatherSite) -> WeatherSite:
    from tests.support.plant_operations import replace_capacity_rows

    solar = tuple(
        replace(
            row,
            storage=replace(row.storage, present=False),
            other_generation=replace(row.other_generation, present=False),
        )
        for row in capacity_rows(site.capacity)
    )
    replace_capacity_rows(site.facts.plant, solar)
    return replace(site, capacity=capacity_of(site.facts.plant))


def test_first_shifted_day_only_affects_a_target_that_can_read_it(
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from pyracast.method_forecasts.inputs import for_target

    system, configuration, site = method_meter
    source = configuration, provider(system, configuration.plant)
    early, settled = _shifted_week(source)
    acquisition(source, "settlement_injection", values=settled)
    today = SLOT.date()
    tomorrow = today + timedelta(days=1)
    acquisition(source, day=today - timedelta(days=1), values=early)
    site = _solar_only(site)
    mixed = prepare(site, SLOT, {}, target_days=(today, tomorrow))
    clean = for_target(mixed, today)
    assert "provisional_clock" not in clean.manifest
    assert not clean.clock_by_day
    assert "age_hours_sha256" not in clean.manifest
    assert "age_hours_sha256" in for_target(mixed, tomorrow).manifest
    assert clean.meter == prepare(site, SLOT, {}, target_days=(today,)).meter
    assert len(clean.meter) - len(for_target(mixed, tomorrow).meter) == 24

    polar = replace(site, plant=replace(site.plant, site=Site(89, 35, 1000)))
    dark = prepare(polar, SLOT, {}, target_days=(tomorrow,))
    assert "provisional_clock" not in dark.manifest
    assert dark.meter == clean.meter


@pytest.mark.parametrize("mounting", ["tracking", "dual_axis"])
def test_stopped_and_late_readings_do_not_change_the_learning_record(
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
    monkeypatch: pytest.MonkeyPatch,
    mounting: str,
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts.standing_hours import LeftOut

    system, configuration, site = method_meter
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    arrays = (assumed_array_for_mounting(mounting),)
    rows = tuple(replace(row, arrays=arrays) for row in capacity_rows(site.capacity))
    site = replace(
        site, capacity=enrol_capacity(configuration.plant, system.admin, SLOT - HOUR, rows)
    )
    interval(configuration, PAIR_START - HOUR, 4, duration=HOUR)
    stopped = LeftOut(((PAIR_START, PAIR_START + HOUR),))
    records = []
    for energy in (0, 15):
        with transaction.atomic():
            interval(configuration, PAIR_START, energy, duration=HOUR)
            with monkeypatch.context() as after_slot:
                after_slot.setattr(timezone, "now", lambda: SLOT + HOUR)
                interval(configuration, PAIR_START + HOUR, energy, duration=HOUR)
            selected = prepare(site, SLOT, {}, recorded_left_out=stopped)
            assert selected.meter == (MeterHour(PAIR_START - HOUR, 4),)
            records.append((selected.manifest["meter_sha256"], selected.unlearnt_hours))
            transaction.set_rollback(True)
    assert records[0] == records[1]


def test_a_stop_keeps_its_age_digest_on_replay_without_a_clock_exclusion(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from pyracast.method_forecasts.inputs import recorded_call
    from pyracast.method_forecasts.standing_hours import LeftOut

    _, configuration, site = method_meter
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    interval(configuration, PAIR_START, 0, duration=HOUR)
    stopped = LeftOut(((PAIR_START, PAIR_START + HOUR),))
    prepared = prepare(site, SLOT, {}, recorded_left_out=stopped)
    assert prepared.unlearnt_hours == {PAIR_START}
    assert "provisional_clock" not in prepared.manifest
    row = held_issue(
        site.facts,
        day=prepared.target_days[-1],
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        inputs=prepared.manifest,
    )
    call = recorded_call(row)
    replay = call.prepare_evidence()
    assert replay.unlearnt_hours == prepared.unlearnt_hours
    assert replay.manifest["age_hours_sha256"] == prepared.manifest["age_hours_sha256"]
    assert "age_hours_sha256" not in call.prepare_evidence(stops_known_at=SLOT).manifest


def test_provisional_clock_only_removes_surviving_rt_and_replays_the_winning_history(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from unittest.mock import patch

    from pyracast.method_forecasts import inputs
    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS
    from pyracast.method_forecasts.clock_evidence import clock_mask
    from pyracast.method_forecasts.inputs import (
        for_target,
        ordinary_history,
        prepare_evidence,
        recorded_call,
    )
    from tests.support.provisional_measurements import hourly_readings

    system, configuration, site = method_meter
    connection = provider(system, configuration.plant)
    source = configuration, connection
    early, settled = _shifted_week(source)
    acquisition(source, "settlement_injection", values=["0"] * 9)
    start = local_day_bounds(DAY, configuration.timezone)[0]
    manual = start + 10 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    for q in range(4):
        interval(configuration, manual + q * HOUR / 4, 1, duration=HOUR / 4)
    original = prepare(site, SLOT, {})
    assert len(original.meter) == 8 * 24
    assert "provisional_clock" not in original.manifest
    clean_issue = held_issue(
        site.facts,
        day=original.target_days[-1],
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        inputs=original.manifest,
    )
    revised = recorded_call(clean_issue).prepare_evidence(stops_known_at=SLOT)
    assert revised.unlearnt_hours == original.unlearnt_hours == frozenset()
    assert "age_hours_sha256" not in original.manifest
    assert "age_hours_sha256" not in revised.manifest
    site = _solar_only(site)
    yesterday = DAY - timedelta(days=1)
    supplied = hourly_readings(early, yesterday)
    acquisition(source, day=yesterday, minute=1, readings=[*supplied, supplied[8]])
    assert prepare(site, SLOT, {}).meter == original.meter
    acquisition(source, day=yesterday, minute=2, values=early)
    shared = inputs.SharedWork()
    with patch.object(inputs, "clock_mask", wraps=clock_mask) as detect:
        assert (
            inputs.history_refusal(
                site, original.target_days, ZERO_HISTORY_THRESHOLDS, as_of=SLOT, shared=shared
            )
            is None
        )
        detect.assert_not_called()
        chosen = prepare(site, SLOT, {}, shared=shared)
        detect.assert_called_once()
    assert len(chosen.meter) == 7 * 24 + 10
    assert chosen.meter[-1] == MeterHour(manual, 4.0)
    assert chosen.meter[-2] == MeterHour(start + 8 * HOUR, 0.0)
    assert not chosen.unlearnt_hours
    assert ordinary_history(chosen).meter == original.meter
    day = chosen.target_days[0]
    held = held_issue(
        site.facts,
        day=day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        issued_at=SLOT,
        cutoff_at=SLOT,
        inputs=chosen.manifest | {"target_runs": chosen.target_runs[day.isoformat()]},
    )
    assert held.inputs["provisional_clock"]["since"] == DAY.isoformat()
    acquisition(source, "settlement_injection", minute=30, values=settled)
    assert len(prepare(site, SLOT, {}).meter) == 8 * 24
    replay = recorded_call(held).prepare(stops_known_at=SLOT)
    assert replay.meter == chosen.meter
    assert replay.manifest["provisional_clock"] == held.inputs["provisional_clock"]
    assert replay.manifest["age_hours_sha256"] == chosen.manifest["age_hours_sha256"]
    assert recorded_inputs_match(held, replay)
    altered = {**held.inputs["provisional_clock"], "through": DAY.isoformat()}
    assert not recorded_inputs_match(
        held, replace(replay, manifest=replay.manifest | {"provisional_clock": altered})
    )
    for n in (22, 23):
        acquisition(source, day=DAY + timedelta(days=n), values=early)
    for n in (24, 25, 26):
        acquisition(source, day=DAY + timedelta(days=n), values=settled)
    today = SLOT.date()
    tomorrow = today + timedelta(days=1)
    prepared = prepare(site, SLOT, {}, target_days=(today, tomorrow))
    for mixed in (
        prepared,
        prepare_evidence(site, SLOT, {}, target_days=(today, tomorrow)),
    ):
        earlier = for_target(mixed, today)
        later = for_target(mixed, tomorrow)
        assert earlier.meter == prepare(site, SLOT, {}, target_days=(today,)).meter
        assert later.meter == prepare(site, SLOT, {}, target_days=(tomorrow,)).meter
        assert len(later.meter) - len(earlier.meter) == 24
        assert len(earlier.unlearnt_hours) == len(later.unlearnt_hours) == 0
        assert len(ordinary_history(earlier).meter) == 13 * 24

    from pyracast.method_forecasts import issue
    from tests.support.forecast_replay import hourly_method

    monkeypatch.setattr(issue, "at_the_age_of_the_readings", lambda calculation, *_: calculation)
    monkeypatch.setattr(
        issue,
        "forecast",
        lambda calculation, selected, days: hourly_method(
            calculation.version, None, status_on=dict.fromkeys(days, "issued")
        )(replace(selected.inputs, target_days=days)),
    )
    with patch.object(
        issue, "record_days", side_effect=[ValueError(), {tomorrow: 6}, {tomorrow: 7}]
    ):
        first, second = issue.compute_rows(site, configuration, prepared, lambda: 0.0)
    assert FAILED_VERSIONS in first.diagnostics
    assert FAILED_VERSIONS not in second.diagnostics
    assert second.inputs["provisional_clock"]["fallback"]


@pytest.mark.parametrize(
    ("tier", "fallback", "dual"),
    [
        (0, True, False),
        (1, False, False),
        (1, True, False),
        (2, False, False),
        (2, True, False),
        (None, False, False),
        (2, False, True),
        (2, True, True),
    ],
)
def test_each_tier_uses_ordinary_readings_only_if_the_mask_costs_the_issue(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
    tier: int | None,
    fallback: bool,
    dual: bool,
) -> None:
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.inputs import ordinary_history
    from tests.support.forecast_replay import hourly_method

    system, configuration, site = method_meter
    source = configuration, provider(system, configuration.plant)
    _shifted_week(source)
    site = _solar_only(site)
    if dual:
        arrays = (assumed_array_for_mounting("dual_axis"),)
        rows = tuple(replace(row, arrays=arrays) for row in capacity_rows(site.capacity))
        site = replace(
            site, capacity=enrol_capacity(configuration.plant, system.admin, SLOT - HOUR, rows)
        )
    chosen = prepare(site, SLOT, {})
    ordinary = ordinary_history(chosen)
    assert len(ordinary.meter) - len(chosen.meter) == 24
    winner = issue.SERVED[tier] if tier is not None else None
    monkeypatch.setattr(
        issue,
        "record_days",
        lambda record: dict.fromkeys(
            chosen.target_days, 6 if tier == 0 and record.inputs.meter == chosen.meter else 7
        ),
    )
    monkeypatch.setattr(issue, "at_the_age_of_the_readings", lambda calculation, *_: calculation)
    monkeypatch.setattr(
        issue,
        "forecast",
        lambda calculation, prepared, days: hourly_method(
            calculation.version,
            None,
            status_on=dict.fromkeys(
                days,
                "issued"
                if calculation == winner and not (fallback and prepared.ordinary)
                else "too_few_members",
            ),
        )(replace(prepared.inputs, target_days=days)),
    )
    issued = issue.compute_rows(site, configuration, chosen, lambda: 0.0)
    assert len(issued) == 2
    for result in issued:
        if winner is None:
            assert result.status == "too_few_members"
        else:
            assert result.status == "issued"
            assert result.version == winner.version
            assert result.inputs["calculation"]["corrected"] == winner.corrected
        if dual:
            assert result.diagnostics["correction_withheld"] == "dual_axis"
            assert "reserve_for" not in result.diagnostics
            assert "centre_runs" not in result.inputs
        pin = result.inputs["provisional_clock"]
        assert pin["fallback"] == fallback
        assert bool(pin["applied"]) != fallback
        assert pin["since"] == (None if fallback else DAY.isoformat())
        expected = ordinary if fallback else chosen
        assert result.inputs["meter_sha256"] == expected.manifest["meter_sha256"]


def test_clock_list_uses_latest_live_issue_and_current_connection(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from django.test import Client
    from django.utils.translation import override

    from pyracast.plants.models import IssueVersionReason, MethodIssueVersion
    from tests.support.api import verified_admin

    system, configuration, site = method_meter
    connection = provider(system, configuration.plant)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + HOUR)
    day = SLOT.date() + timedelta(days=1)
    pin = {
        "connection": connection.pk,
        "period": connection.revision,
        "rt": connection.provider_plant_id,
        "settlement": connection.settlement_plant_id,
        "since": DAY.isoformat(),
    }
    url = "/admin/plants/?issue=provisional_clock"
    assert Client().get(url).status_code == 302
    client, _ = verified_admin()
    assert not client.get(url).context["plants"]
    held_issue(
        site.facts,
        day=day + timedelta(days=1),
        origin=MethodIssueOrigin.LIVE,
        slot=SLOT,
        issued_at=SLOT,
        inputs={},
    )
    issue = held_issue(
        site.facts,
        day=day,
        origin=MethodIssueOrigin.LIVE,
        reference_at=SLOT,
        slot=SLOT + timedelta(minutes=1),
        issued_at=SLOT + timedelta(minutes=1),
        inputs={"provisional_clock": pin},
    )
    held_issue(
        site.facts,
        day=day - timedelta(days=1),
        origin=MethodIssueOrigin.LIVE,
        slot=SLOT + HALF,
        issued_at=SLOT + HALF,
        inputs={},
    )
    with override("en"):
        page = client.get(url)
        listed = page.context["plants"]
        assert [p.id for p in listed] == [system.region.pk]
        assert "2026" in listed[0].issue_reasons[0]
    MethodIssueVersion.objects.create(
        issue=issue,
        plant=issue.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        reason=IssueVersionReason.CAPACITY_RECORD,
        calculated_at=SLOT,
        committed_at=SLOT + HALF,
        inputs={},
        payloads=issue.payloads,
        steps=issue.steps,
    )
    assert not client.get(url).context["plants"]
    held_issue(
        site.facts,
        day=day,
        origin=MethodIssueOrigin.LIVE,
        slot=SLOT + HALF,
        issued_at=SLOT + HALF,
        inputs={"provisional_clock": {**pin, "period": connection.revision + 1}},
    )
    assert not client.get(url).context["plants"]


def test_older_meter_revision_changes_clock_state_and_new_evidence_cannot_leak(
    monkeypatch: pytest.MonkeyPatch,
    method_meter: tuple[System, PlantConfiguration, WeatherSite],
) -> None:
    from pyracast.method_forecasts.refresh_reads import meter_states

    system, configuration, site = method_meter
    source = configuration, provider(system, configuration.plant)
    pk = configuration.plant_id

    def state() -> dict[str, int]:
        return meter_states(
            {pk: site.facts.history_from}, SLOT.date(), SLOT, {pk: site.measurement_basis}
        )[pk].values

    ineligible = state()
    acquisition(source, day=DAY)
    assert state() == ineligible
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    site = _solar_only(site)
    before = state()
    other, neighbour = neutral_plant(monkeypatch, label="another-clock")
    assert neighbour.current_configuration is not None
    acquisition((neighbour.current_configuration, provider(other, neighbour)), day=DAY)
    assert state() == before
    acquisition(source, "settlement_injection", day=DAY)
    updated = state()
    assert updated != before
    acquisition(source, "settlement_injection", day=DAY, minute=1, available_at=SLOT + HOUR)
    assert state() == updated
    acquisition(
        source,
        "settlement_injection",
        day=DAY,
        minute=2,
        collected_at=SLOT,
        available_at=SLOT - HOUR,
    )
    assert state() != updated
    current = meter_states(
        {pk: site.facts.history_from}, SLOT.date(), SLOT, {pk: site.measurement_basis}
    )[pk]
    assert max(current.arrivals.values()) == SLOT
