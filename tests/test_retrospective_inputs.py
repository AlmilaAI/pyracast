from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecast_method.contract import MeterHour, PlantFacts, Site
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.assemble import meter_digest
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssueStatus, ProductionObservation
from tests.support.method_issues import SLOT, capacity_of, enroll, neutral_plant
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)

RUN_SLOT = datetime(2026, 11, 2, SLOT.hour, SLOT.minute, tzinfo=UTC)
TARGET = RUN_SLOT.date() + timedelta(days=1)


@pytest.fixture
def weather_site(monkeypatch: pytest.MonkeyPatch) -> WeatherSite:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    site = PlantFacts(Site(39, 35, 1000), system.region.timezone, (), ())
    return WeatherSite(site, facts, capacity_of(facts.plant), RUN_SLOT, Mode.PAID, "net_export")


def test_live_inputs_use_both_days_without_retrospective_metadata(
    weather_site: WeatherSite,
) -> None:
    live = prepare(weather_site, RUN_SLOT, {})
    assert live.inputs.target_days == (TARGET, TARGET + timedelta(days=1))
    assert set(live.target_runs) == {day.isoformat() for day in live.inputs.target_days}
    assert not {"meter_known_by", "target_days"} & live.manifest.keys()


def test_explicit_live_defaults_preserve_prepared_inputs(weather_site: WeatherSite) -> None:
    live = prepare(weather_site, RUN_SLOT, {})
    assert prepare(weather_site, RUN_SLOT, {}, target_days=None, meter_known_by=None) == live


def test_preparation_selects_only_the_requested_target_and_preserves_history(
    weather_site: WeatherSite,
) -> None:
    from tests.support.retrospective import held_run

    held_run(RUN_SLOT.replace(hour=0, minute=0), fetched_at=RUN_SLOT)
    held_run(RUN_SLOT.replace(hour=0, minute=0) - timedelta(days=1), fetched_at=RUN_SLOT)
    live = prepare(weather_site, RUN_SLOT, {})
    one_day = prepare(weather_site, RUN_SLOT, {}, target_days=(TARGET,))
    assert one_day.inputs.target_days == (TARGET,)
    assert one_day.inputs.runs
    assert {run.day for run in one_day.inputs.runs} == {TARGET}
    assert one_day.inputs.history == live.inputs.history
    assert set(one_day.target_runs) == {TARGET.isoformat()}
    assert one_day.manifest["target_days"] == [TARGET.isoformat()]


def test_an_input_failure_emits_only_the_prepared_target(weather_site: WeatherSite) -> None:
    from pyracast.method_forecasts.issue import failure_rows

    live = prepare(weather_site, RUN_SLOT, {})
    day = TARGET.isoformat()
    one_day = replace(
        live,
        inputs=replace(live.inputs, target_days=(TARGET,)),
        target_runs={day: live.target_runs[day]},
        elevations={day: live.elevations[day]},
    )
    rows = failure_rows(weather_site, None, MethodIssueStatus.METHOD_ERROR, {}, prepared=one_day)
    assert [(row.target_date, row.status) for row in rows] == [(TARGET, "method_error")]


def test_retrospective_meter_uses_the_request_vintage_and_stops_before_the_slot_day(
    weather_site: WeatherSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = weather_site.facts.plant
    configuration = plant.current_configuration
    assert configuration is not None
    member = configuration.created_by
    provider = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="40X000000000001R",
        name="Plant",
        connected_by=member,
    )
    start, end = local_day_bounds(DAY, weather_site.plant.timezone)
    hour = timedelta(hours=1)
    known_by = RUN_SLOT + 4 * hour
    acquired = acquisition(
        (configuration, provider),
        values=["26"] * 3 + [None] * 21,
        collected_at=RUN_SLOT + hour,
        available_at=RUN_SLOT + hour,
    )
    acquisition(
        (configuration, provider),
        minute=1,
        values=["99"] * 24,
        collected_at=known_by + hour,
        available_at=known_by + hour,
    )
    monkeypatch.setattr(timezone, "now", lambda: RUN_SLOT + 2 * hour)
    save_incident(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start + hour,
        ends_at=start + 2 * hour,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=end,
        ends_at=end + hour,
        energy_mwh=42,
        quality="valid",
        source="meter correction",
        recorded_by=member,
    )

    result = prepare(weather_site, known_by, {}, meter_known_by=known_by)
    assert [(row.start, row.energy_mwh) for row in result.inputs.meter] == [
        (start, 26),
        (start + 2 * hour, 26),
    ]
    assert result.manifest["meter_snapshot_ids"] == [acquired.pk]
    assert result.manifest["meter_known_by"] == known_by.isoformat()


@pytest.mark.parametrize("effect", ["unknown", "plant_stopped"], ids=["unknown", "stop"])
def test_live_and_past_day_training_keep_meter_under_an_outage_of_unknown_capacity(
    weather_site: WeatherSite, monkeypatch: pytest.MonkeyPatch, effect: str
) -> None:
    plant = weather_site.facts.plant
    configuration = plant.current_configuration
    assert configuration is not None
    member = configuration.created_by
    provider = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="40X000000000001R",
        name="Plant",
        connected_by=member,
    )
    acquisition((configuration, provider), values=["26"] * 3 + [None] * 21)
    start, _ = local_day_bounds(DAY, weather_site.plant.timezone)
    hour = timedelta(hours=1)
    known_by = RUN_SLOT + 4 * hour
    initial_meter = tuple(MeterHour(start + index * hour, 26.0) for index in range(3))
    initial_digest = meter_digest(initial_meter)
    before_live = prepare(weather_site, RUN_SLOT, {})
    before_past = prepare(weather_site, known_by, {}, meter_known_by=known_by)
    assert (before_live.inputs.meter, before_live.manifest["meter_sha256"]) == (
        initial_meter,
        initial_digest,
    )
    assert (before_past.inputs.meter, before_past.manifest["meter_sha256"]) == (
        initial_meter,
        initial_digest,
    )

    monkeypatch.setattr(timezone, "now", lambda: RUN_SLOT - hour)
    save_incident(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start + hour,
        ends_at=start + 2 * hour,
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )

    expected = initial_meter if effect == "unknown" else (initial_meter[0], initial_meter[2])
    digest = meter_digest(expected)
    live = prepare(weather_site, RUN_SLOT, {})
    past = prepare(weather_site, known_by, {}, meter_known_by=known_by)
    assert (
        (live.inputs.meter, live.manifest["meter_sha256"]),
        (past.inputs.meter, past.manifest["meter_sha256"]),
    ) == ((expected, digest), (expected, digest))


def test_a_past_day_estimate_pins_an_outage_on_its_target_day_and_none_after_it(
    weather_site: WeatherSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = weather_site.facts.plant
    configuration = plant.current_configuration
    assert configuration is not None
    member = configuration.created_by
    target_start, target_end = local_day_bounds(TARGET, weather_site.plant.timezone)
    hour = timedelta(hours=1)
    known_by = target_end + hour
    unpinned = prepare(weather_site, known_by, {}, target_days=(TARGET,), meter_known_by=known_by)
    monkeypatch.setattr(timezone, "now", lambda: known_by)

    def outage(starts_at: datetime) -> int:
        incident = save_incident(
            Member(member),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="grid",
            title="Grid outage",
            notes="",
            starts_at=starts_at,
            ends_at=starts_at + hour,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
        return incident.revisions.get().pk

    on_target_day = outage(target_start + 10 * hour)
    outage(target_end)

    past = prepare(weather_site, known_by, {}, target_days=(TARGET,), meter_known_by=known_by)
    assert past.manifest["incident_revision_ids"] == [on_target_day]
    assert past.inputs.meter == unpinned.inputs.meter
    assert past.manifest["meter_sha256"] == unpinned.manifest["meter_sha256"]
