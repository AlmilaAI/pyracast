from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.plants.measurements import (
    MEASUREMENT_POLICY,
    latest_measurement_day,
    meter_hours_by_source,
    production_identity_current,
    select_measurements,
    select_plant_meter,
    select_provider_measurements,
    selection_fingerprint,
)
from pyracast.plants.models import (
    CalibrationRun,
    MeasurementBasis,
    PlantConfiguration,
    ProductionObservation,
)
from tests.support.domain import NOW, plant_today
from tests.support.provisional_measurements import DAY, acquisition, hourly_readings
from tests.support.provisional_measurements import source as source

pytestmark = pytest.mark.django_db(transaction=True)


def test_hour_precedence_preserves_zero_fallback_and_manual_quality(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    realtime = acquisition(source, values=["9"] * 6)
    settlement = acquisition(
        source, "settlement_injection", values=["0", None, "-1", "bad", "4", "5"]
    )
    start, end = local_day_bounds(DAY, configuration.timezone)
    manual = ProductionObservation.objects.create(
        plant=configuration.plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=start + timedelta(hours=4, minutes=30),
        ends_at=start + timedelta(hours=5),
        energy_mwh=1,
        quality="invalid",
        source="manual",
        recorded_by=configuration.created_by,
    )
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert [(row.energy_mwh, row.source, row.quality) for row in rows] == [
        (0, "settlement_injection", "valid"),
        (9, "realtime_generation", "valid"),
        (9, "realtime_generation", "valid"),
        (9, "realtime_generation", "valid"),
        (1, "manual", "invalid"),
        (5, "settlement_injection", "valid"),
    ]
    assert set(ids) == {realtime.pk, settlement.pk}
    assert rows[4].pk == manual.pk
    assert all(row.ends_at - row.starts_at == timedelta(hours=1) for row in rows if row.snapshot)
    assert latest_measurement_day(configuration, end, NOW, manual.pk) == DAY


def test_the_meter_gives_no_latest_day_to_a_plant_measured_at_its_inverters(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    acquisition(source, values=["9"] * 24)
    _, end = local_day_bounds(DAY, configuration.timezone)
    assert latest_measurement_day(configuration, end, NOW, 0) == DAY
    configuration.measurement_basis = MeasurementBasis.AC_GENERATION
    assert latest_measurement_day(configuration, end, NOW, 0) is None


def test_latest_per_source_never_backfills_an_older_acquisition(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    old = acquisition(source, values=["20"] * 24)
    latest = acquisition(source, minute=1, values=["1", None])
    old_settlement = acquisition(source, "settlement_injection", values=["30"] * 24)
    acquisition(source, "settlement_injection", minute=1, values=[None, "2", "3"])
    start, end = local_day_bounds(DAY, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert [row.energy_mwh for row in rows] == [1, 2, 3]
    assert old.pk not in ids
    assert old_settlement.pk not in ids
    assert latest.pk in ids
    assert len(rows) == 3


ANSWERS_WITHOUT_A_READING = [
    pytest.param([], id="no-rows"),
    pytest.param(hourly_readings([None] * 24), id="no-totals"),
    pytest.param(
        [{**row, "reported": False} for row in hourly_readings(["20"] * 24)], id="unreported"
    ),
]


@pytest.mark.parametrize("kind", ["realtime_generation", "settlement_injection"])
@pytest.mark.parametrize("readings", ANSWERS_WITHOUT_A_READING)
def test_an_answer_without_a_reading_never_hides_an_earlier_one(
    source: tuple[PlantConfiguration, EpiasConnection],
    kind: str,
    readings: list[dict[str, object]],
) -> None:
    configuration, _ = source
    earlier = acquisition(source, kind, values=["20"] * 24)
    acquisition(source, kind, minute=1, readings=readings)
    start, end = local_day_bounds(DAY, configuration.timezone)
    hours = meter_hours_by_source(configuration.plant, start, end, NOW)
    collected = {start + timedelta(hours=hour): 20.0 for hour in range(24)}
    assert (hours.provisional, hours.settlement) == (
        (collected, {}) if kind == "realtime_generation" else ({}, collected)
    )
    for rows, ids in (
        select_measurements(configuration, start, end, NOW),
        select_provider_measurements(configuration, start, end, NOW),
    ):
        assert [(row.energy_mwh, row.source) for row in rows] == [(20, kind)] * 24
        assert ids == [earlier.pk]
    meter, dropped = select_plant_meter(configuration.plant, start, end, NOW)
    assert [(row.energy_mwh, row.quality) for row in meter] == [(20, "valid")] * 24
    assert dropped == 0
    assert latest_measurement_day(configuration, end, NOW, 0) == DAY


def test_an_empty_reread_keeps_a_partial_answer_until_an_answer_with_readings_replaces_it(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    partial = acquisition(source, values=["5", None, "7"])
    acquisition(source, minute=1, values=[])
    start, end = local_day_bounds(DAY, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (start, 5),
        (start + timedelta(hours=2), 7),
    ]
    assert ids == [partial.pk]
    zeros = acquisition(source, minute=2, values=["0"] * 24)
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert [row.energy_mwh for row in rows] == [0] * 24
    assert ids == [zeros.pk]


def test_equal_energy_settlement_replaces_provisional_fingerprint(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    acquisition(source)
    start, end = local_day_bounds(DAY, configuration.timezone)
    provisional, _ = select_measurements(configuration, start, end, NOW)
    assert len(provisional) == 24
    before = selection_fingerprint(configuration, provisional, NOW)[0]
    acquisition(source, minute=1)
    repeated, _ = select_measurements(configuration, start, end, NOW)
    assert selection_fingerprint(configuration, repeated, NOW)[0] == before
    acquisition(source, "settlement_injection")
    settled, _ = select_measurements(configuration, start, end, NOW)
    assert selection_fingerprint(configuration, settled, NOW)[0] != before


@pytest.mark.parametrize("field", ["collected_at", "available_at"])
def test_provider_acquisition_cutoff_rejects_future_vintage(
    source: tuple[PlantConfiguration, EpiasConnection], field: str
) -> None:
    configuration, _ = source
    old = acquisition(source, values=["1"])
    future: dict[str, Any] = {field: NOW + timedelta(seconds=1)}
    acquisition(source, minute=1, values=["2"], **future)
    start, end = local_day_bounds(DAY, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert ids == [old.pk]
    assert [row.energy_mwh for row in rows] == [1]


@pytest.mark.parametrize(
    "changes",
    [
        {"provider_plant": {"id": 77, "eic": "EIC"}},
        {"provider_plant": {"id": 2, "eic": "OTHER"}},
        {"normalization_policy": "unknown"},
    ],
)
def test_provisional_rejects_wrong_identity_or_unknown_normalization(
    source: tuple[PlantConfiguration, EpiasConnection], changes: dict[str, Any]
) -> None:
    configuration, _ = source
    acquisition(source, **changes)
    start, end = local_day_bounds(DAY, configuration.timezone)
    assert select_measurements(configuration, start, end, NOW) == ([], [])


def test_native_hours_and_missingness_are_preserved(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    readings = hourly_readings(["0", "NaN", "Infinity", "-1", None])
    valid = readings[0]
    snapshot = acquisition(
        source,
        readings=[
            *readings,
            None,
            {**valid, "reported": False, "total_mwh": "90"},
            {**valid, "period_start": "2026-11-01T00:00:00"},
            {**valid, "period_start": "2026-11-01T00:30:00+03:00"},
            {**valid, "period_start": "bad"},
        ],
    )
    start, end = local_day_bounds(DAY, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert ids == [snapshot.pk]
    assert [(row.starts_at, row.ends_at, row.energy_mwh) for row in rows] == [
        (start, start + timedelta(hours=1), 0)
    ]
    assert select_measurements(configuration, start, end, start) == ([], [])


def test_pinned_sources_replay_their_selection(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    realtime = acquisition(source, values=["1", "2"])
    settlement = acquisition(source, "settlement_injection", values=["5", None])
    start, end = local_day_bounds(DAY, configuration.timezone)
    original, ids = select_measurements(configuration, start, end, NOW)
    acquisition(source, minute=1, values=["9", "9"])
    acquisition(source, "settlement_injection", minute=1, values=["7", "7"])
    replay, pinned = select_measurements(
        configuration, start, end, NOW, production_snapshot_ids=ids
    )
    assert [row.energy_mwh for row in original] == [5, 2]
    assert replay == original
    assert set(pinned) == {realtime.pk, settlement.pk}
    assert select_measurements(configuration, start, end, NOW, production_snapshot_ids=[]) == (
        [],
        [],
    )


@pytest.mark.parametrize("change", ["eic", "job_kind", "normalization"])
def test_provisional_identity_guard_checks_service_specific_identity(
    source: tuple[PlantConfiguration, EpiasConnection], change: str
) -> None:
    configuration, connection = source
    snapshot = acquisition(source)
    run = CalibrationRun(
        plant=configuration.plant,
        configuration=configuration,
        production_snapshot_ids=[snapshot.pk],
        measurement_selection_policy=MEASUREMENT_POLICY,
    )
    assert production_identity_current(run)
    connection.enabled = False
    connection.save(update_fields=("enabled",))
    assert production_identity_current(run)
    # Renumbering provider_plant_id under the same code keeps calibration current (Ruling 1).
    connection.provider_plant_id = 3
    connection.save(update_fields=("provider_plant_id",))
    assert production_identity_current(run)
    if change == "eic":
        connection.eic = "40X000000000002P"
        connection.save(update_fields=("eic",))
    elif change == "job_kind":
        snapshot.job.source_kind = "settlement_injection"
        snapshot.job.save(update_fields=("source_kind",))
    else:
        unknown = acquisition(source, minute=1, normalization_policy="unknown")
        run.production_snapshot_ids = [unknown.pk]
    assert not production_identity_current(run)
    run.production_snapshot_ids = []
    assert production_identity_current(run)


def test_provisional_selection_requires_enabled_net_export_connection(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, connection = source
    snapshot = acquisition(source)
    connection.settlement_plant_id = None
    connection.save(update_fields=("settlement_plant_id",))
    start, end = local_day_bounds(DAY, configuration.timezone)
    assert select_measurements(configuration, start, end, NOW)[1] == [snapshot.pk]
    configuration.measurement_basis = "ac_generation"
    assert select_measurements(configuration, start, end, NOW) == ([], [])
    configuration.measurement_basis = "net_export"
    connection.enabled = False
    connection.save(update_fields=("enabled",))
    assert select_measurements(configuration, start, end, NOW) == ([], [])


def test_invalid_job_source_and_unknown_policy_are_rejected(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    snapshot = acquisition(source)
    snapshot.job.source_kind = "settlement_injection"
    snapshot.job.save(update_fields=("source_kind",))
    start, end = local_day_bounds(DAY, configuration.timezone)
    assert select_measurements(configuration, start, end, NOW) == ([], [])
    with pytest.raises(ValueError, match="Unknown measurement"):
        select_measurements(configuration, start, end, NOW, policy="unknown")


def test_latest_day_includes_provisional_but_only_completed_local_dates(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    acquisition(source)
    start, end = local_day_bounds(DAY, configuration.timezone)
    assert latest_measurement_day(configuration, end, NOW, 0) == DAY
    assert latest_measurement_day(configuration, end - timedelta(minutes=1), NOW, 0) is None
    assert select_measurements(configuration, start + timedelta(minutes=30), end, NOW)[0][
        0
    ].starts_at == start + timedelta(hours=1)


@pytest.mark.parametrize("quality", ["valid", "invalid", "outage", "curtailed"])
def test_any_manual_quality_suppresses_provider_hour_with_pinned_watermark(
    source: tuple[PlantConfiguration, EpiasConnection], quality: str
) -> None:
    configuration, _ = source
    snapshot = acquisition(source, values=["9"])
    start, end = local_day_bounds(DAY, configuration.timezone)
    manual = ProductionObservation.objects.create(
        plant=configuration.plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=start,
        ends_at=start + timedelta(minutes=30),
        energy_mwh=1,
        quality=quality,
        source="manual",
        recorded_by=configuration.created_by,
    )
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert ids == []
    assert [(row.energy_mwh, row.quality, row.source) for row in rows] == [(1, quality, "manual")]
    before_manual, ids = select_measurements(
        configuration, start, end, NOW, observation_id_cutoff=manual.pk - 1
    )
    assert ids == [snapshot.pk]
    assert [row.energy_mwh for row in before_manual] == [9]


@pytest.mark.parametrize("boundary", ["snapshot", "job"])
def test_acquisitions_cannot_cross_configuration_boundaries(
    source: tuple[PlantConfiguration, EpiasConnection], boundary: str
) -> None:
    configuration, _ = source
    snapshot = acquisition(source)
    other = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=configuration.plant.region_id,
        plant=configuration.plant,
        binding=configuration.binding,
        region_revision=configuration.region_revision,
        latitude=configuration.latitude,
        longitude=configuration.longitude,
        timezone=configuration.timezone,
        revision=2,
        measurement_basis="net_export",
        created_by=configuration.created_by,
    )
    with pytest.raises(IntegrityError), transaction.atomic():  # noqa: PT012 -- validate before commit.
        if boundary == "snapshot":
            snapshot.configuration = other
            snapshot.save(update_fields=("configuration",))
        else:
            snapshot.job.configuration = other
            snapshot.job.save(update_fields=("configuration",))
        start, end = local_day_bounds(DAY, configuration.timezone)
        assert select_measurements(configuration, start, end, NOW) == ([], [])
        assert select_measurements(
            configuration, start, end, NOW, production_snapshot_ids=[snapshot.pk]
        ) == ([], [])


def test_the_provisional_and_settlement_meters_are_read_apart_and_missing_stays_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.meter_periods import Meter, attach
    from tests.support.plant_operations import make_plant
    from tests.support.provisional_measurements import SAMPLE_EIC

    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    attach(
        monkeypatch,
        plant,
        system.admin,
        configuration.created_at,
        Meter(realtime=1, settlement=77, code=SAMPLE_EIC),
    )
    connection = attach(
        monkeypatch,
        plant,
        system.admin,
        configuration.created_at + timedelta(minutes=1),
        Meter(realtime=2, settlement=77, code=SAMPLE_EIC),
    )
    configuration.refresh_from_db()
    current = (configuration, connection)
    acquisition(current, values=["26"] * 24)
    acquisition(current, "settlement_injection", values=["25"] * 24)
    acquisition(current, minute=1, values=["27"] * 12 + [None] + ["27"] * 11)
    newer = PlantConfiguration.objects.create(
        production_start=plant_today(),
        region_id=configuration.plant.region_id,
        plant=configuration.plant,
        binding=configuration.binding,
        region_revision=configuration.region_revision,
        latitude=configuration.latitude,
        longitude=configuration.longitude,
        timezone=configuration.timezone,
        revision=configuration.revision + 1,
        eic=configuration.eic,
        code_run=configuration.code_run,
        measurement_basis="net_export",
        created_by=configuration.created_by,
    )
    acquisition((newer, connection), minute=2, values=[None] * 13 + ["30"] + [None] * 10)
    start, end = local_day_bounds(DAY, configuration.timezone)
    ProductionObservation.objects.create(
        plant=configuration.plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=start + timedelta(hours=10),
        ends_at=start + timedelta(hours=11),
        energy_mwh=99,
        source="meter",
        recorded_by=configuration.created_by,
    )
    next_day = DAY + timedelta(days=1)
    acquisition(current, day=next_day, values=["24"] * 24)
    earlier_period = acquisition(current, "settlement_injection", day=next_day, values=["23"] * 24)
    EpiasCollectionJob.objects.filter(pk=earlier_period.job_id).update(connection_revision=1)
    _, next_end = local_day_bounds(next_day, configuration.timezone)

    hours = meter_hours_by_source(configuration.plant, start, next_end, NOW)

    def hour(index: int) -> datetime:
        return start + timedelta(hours=index)

    assert hours.provisional == {
        **{hour(index): 27.0 for index in range(24) if index != 12},
        hour(13): 30.0,
        **{hour(index): 24.0 for index in range(24, 48)},
    }
    assert hours.settlement == {hour(index): 25.0 for index in range(24)}
    rows, _ = select_measurements(configuration, start, end, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [
        (hour(index), 99.0 if index == 10 else 25.0) for index in range(24)
    ]


def test_only_whole_publications_replace_a_complete_day(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    configuration, _ = source
    start, end = local_day_bounds(DAY, configuration.timezone)
    acquisition(source, values=["1", "2"])
    second = acquisition(source, minute=1, values=[None, None, "0", "3"])
    empty = acquisition(source, minute=2, values=[])
    for cutoff in (second.available_at, empty.available_at):
        rows, ids = select_measurements(configuration, start, end, cutoff)
        assert ids == [second.pk]
        assert [(r.starts_at, r.energy_mwh) for r in rows] == [
            (start + timedelta(hours=2), 0),
            (start + timedelta(hours=3), 3),
        ]
    full = acquisition(source, minute=3, values=["20"] * 24, complete=True)
    partial = acquisition(source, minute=4, values=["7"])
    zeros = acquisition(source, minute=5, values=["0"] * 24, complete=True)
    rows, ids = select_measurements(configuration, start, end, zeros.available_at)
    assert ids == [zeros.pk]
    assert [r.energy_mwh for r in rows] == [0] * 24
    for version in ("v2", "v3"):
        rows, ids = select_measurements(
            configuration,
            start,
            end,
            NOW,
            production_snapshot_ids=[full.pk, partial.pk],
            policy=f"manual-over-settlement-over-provisional-hour-{version}",
        )
        assert (ids, [r.energy_mwh for r in rows]) == ([partial.pk], [7])
    rows, ids = select_measurements(configuration, start, end, partial.available_at)
    assert (ids, [r.energy_mwh for r in rows]) == ([full.pk], [20] * 24)


@pytest.mark.parametrize("invalid", ["normalization", "source", "id", "eic"])
def test_an_inadmissible_publication_cannot_hide_the_last_valid_day(
    source: tuple[PlantConfiguration, EpiasConnection], invalid: str
) -> None:
    configuration, _ = source
    earlier = acquisition(source, complete=True, values=["20"] * 24)
    later = acquisition(
        source,
        minute=1,
        complete=True,
        values=["7"] * 24,
        normalization_policy="unknown"
        if invalid == "normalization"
        else earlier.normalization_policy,
    )
    jobs = EpiasCollectionJob.objects.filter(pk=later.job_id)
    if invalid == "source":
        jobs.update(source_kind="settlement_injection")
    elif invalid in ("id", "eic"):
        jobs.update(
            provider_plant=later.provider_plant | {invalid: 9 if invalid == "id" else "OTHER"}
        )
    start, end = local_day_bounds(DAY, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, NOW)
    meter, dropped = select_plant_meter(configuration.plant, start, end, NOW)
    hours = meter_hours_by_source(configuration.plant, start, end, NOW)
    assert ([r.energy_mwh for r in rows], ids) == ([20] * 24, [earlier.pk])
    assert (meter, dropped) == (rows, 0)
    assert hours.provisional == {start + timedelta(hours=h): 20 for h in range(24)}
    assert hours.settlement == {}


def test_a_complete_publication_committing_during_a_partial_read_is_used_once_visible(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    from tests.support.concurrency import behind_open_transaction

    configuration, _ = source
    start, end = local_day_bounds(DAY, configuration.timezone)
    partial = acquisition(source, minute=1, values=["0"])
    full, (rows, ids) = behind_open_transaction(
        lambda: acquisition(source, complete=True),
        lambda: select_measurements(configuration, start, end, NOW),
        expect_waiter="returns",
    )
    assert ids == [partial.pk]
    assert [r.energy_mwh for r in rows] == [0]
    rows, ids = select_measurements(configuration, start, end, NOW)
    assert ids == [full.pk]
    assert [r.energy_mwh for r in rows] == [26] * 24


def test_enriched_meter_retains_both_products_under_edits_reversals_and_outages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.operations import save_incident
    from pyracast.plants.measurements import select_production_measurements
    from pyracast.plants.models import ProductionImportJob
    from pyracast.plants.production import production_history
    from pyracast.plants.production_import_analysis import Reading
    from pyracast.plants.production_import_reader import Record
    from pyracast.plants.production_import_writes import chunks, classify
    from tests.support.plant_operations import make_plant
    from tests.support.production_changes import edit, provider, revert_token, write

    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    link = provider(system, plant)
    EpiasConnection.objects.filter(pk=link.pk).update(settlement_plant_id=None)
    link.refresh_from_db()
    pair = (config, link)
    start, end = local_day_bounds(DAY, config.timezone)
    hour = timedelta(hours=1)
    acquisition(pair, values=["20"] * 24, complete=True)
    acquisition(pair, minute=1, values=["0"])
    EpiasConnection.objects.filter(pk=link.pk).update(settlement_plant_id=77)
    link.refresh_from_db()
    settled = acquisition(pair, "settlement_injection", values=["19"] * 24, complete=True)
    acquisition(pair, "settlement_injection", minute=1, values=["0"])
    restored = start + 12 * hour
    revision = write(system, plant, [edit(restored, 7)])["ids"][0]
    write(
        system,
        plant,
        [
            edit(
                restored,
                0,
                revision_id=revision,
                action="revert",
                expected_revert_token=revert_token(plant, restored),
            )
        ],
    )
    for h, minutes, count in [(1, 60, 1), (2, 30, 2), (3, 30, 1), (4, 15, 4), (5, 15, 3)]:
        for i in range(count):
            begin = start + h * hour + timedelta(minutes=minutes * i)
            ProductionObservation.objects.create(
                plant=plant,
                configuration=config,
                measurement_basis=config.measurement_basis,
                starts_at=begin,
                ends_at=begin + timedelta(minutes=minutes),
                energy_mwh=1,
                source="meter",
                recorded_by=system.member,
            )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Interruption",
        notes="",
        starts_at=start + 14 * hour,
        ends_at=start + 15 * hour,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    rows, ids = select_measurements(config, start, end, NOW)
    assert [(r.energy_mwh, r.source) for r in rows if r.starts_at == restored] == [
        (19, "settlement_injection")
    ]
    assert ids == [settled.pk]
    selected = select_production_measurements(plant, config, start, end, NOW).selection
    assert selected.effective == rows
    assert (selected.providers, ids) == select_provider_measurements(config, start, end, NOW)
    assert [r.energy_mwh for r in selected.providers] == [19] * 24
    meter, _ = select_plant_meter(plant, start, end, NOW)
    assert {r.starts_at: r.energy_mwh for r in meter} == {
        start + h * hour: {1: 1, 2: 2, 4: 4}.get(h, 19) for h in range(24) if h not in (3, 5, 14)
    }
    hours = meter_hours_by_source(plant, start, end, NOW)
    assert hours.provisional == {start + h * hour: 20 for h in range(24)}
    assert hours.settlement == {start + h * hour: 19 for h in range(24)}
    history = production_history(plant, start_date=DAY, end_date=DAY)
    assert history["intervals"][12]["effective"]["energy_mwh"] == 19
    assert history["intervals"][14]["effective"]["quality"] == "outage"
    incoming = Reading(
        Record("", 1, ()),
        restored.isoformat(),
        "19",
        restored,
        restored + hour,
        DAY,
        Decimal(19),
        "valid",
        "meter",
    )
    (chunk,) = chunks([incoming])
    changes = classify(ProductionImportJob(plant=plant, configuration=config), chunk, NOW)
    assert changes.counts["unchanged"] == 1


def test_a_partial_day_in_a_new_configuration_overlays_only_its_own_hours(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    config, connection = source
    acquisition(source, values=["20"] * 24, complete=True)
    new = PlantConfiguration.objects.create(
        production_start=config.production_start,
        region_id=config.plant.region_id,
        plant=config.plant,
        binding=config.binding,
        region_revision=config.region_revision,
        latitude=config.latitude,
        longitude=config.longitude,
        timezone=config.timezone,
        revision=config.revision + 1,
        measurement_basis="net_export",
        created_by=config.created_by,
    )
    acquisition((new, connection), minute=1, values=["0"])
    start, end = local_day_bounds(DAY, config.timezone)
    rows, dropped = select_plant_meter(config.plant, start, end, NOW)
    assert dropped == 0
    assert [r.energy_mwh for r in rows] == [0] + [20] * 23
    assert meter_hours_by_source(config.plant, start, end, NOW).provisional == {
        start + timedelta(hours=h): 20 if h else 0 for h in range(24)
    }


def test_change_review_compares_against_the_retained_settlement_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from pyracast.change_requests.operations import submit_production
    from pyracast.change_requests.preparation import production_context
    from tests.support.change_request_boundaries import make_request_case
    from tests.support.production_changes import edit, provider

    case = make_request_case(monkeypatch)
    config = case.plant.current_configuration
    assert config is not None
    pair = config, provider(case.system, case.plant)
    acquisition(pair, "settlement_injection", complete=True)
    acquisition(pair, "settlement_injection", minute=1, values=["0"])
    start, _ = local_day_bounds(DAY, config.timezone)
    request = submit_production(
        *case.scope(case.proposer),
        configuration_id=config.pk,
        unit="MWh",
        changes=[edit(start + timedelta(hours=12), 3)],
        reason="Meter check",
        idempotency_key=uuid4(),
    )
    (item,) = production_context(request)
    assert item["automatic"] is not None
    assert item["automatic"]["energy_mwh"] == 26
    assert item["automatic"]["source_kind"] == "settlement_injection"
    assert item["current"] == item["automatic"]


def test_provider_decode_quantizes_sub_wh_readings_and_returns_float_measurements(
    source: tuple[PlantConfiguration, EpiasConnection],
) -> None:
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from pyracast.provider_readings import decode_provider_hour

    configuration, _ = source
    zone = ZoneInfo(configuration.timezone)
    start, end = local_day_bounds(DAY, configuration.timezone)
    raw_values: list[object] = [
        "12.345",
        "0.0317925",
        "0.0000004",
        "-0.0",
        "1000000000",
        "-1",
        True,
        "1e1000000",
        "-1e1000000",
    ]
    readings = [
        {
            "period_start": (start + timedelta(hours=hour)).isoformat(),
            "period_end": (start + timedelta(hours=hour + 1)).isoformat(),
            "total_mwh": value,
        }
        for hour, value in enumerate(raw_values)
    ]
    decoded = [decode_provider_hour(row, DAY, zone) for row in readings]
    assert [row.energy_mwh if row is not None else None for row in decoded] == [
        Decimal("12.345000"),
        Decimal("0.031793"),
        Decimal("0.000000"),
        Decimal("0.000000"),
        None,
        None,
        None,
        None,
        None,
    ]
    assert all(isinstance(row.energy_mwh, Decimal) for row in decoded[:4] if row is not None)
    assert decoded[3] is not None
    assert not decoded[3].energy_mwh.is_signed()

    acquisition(source, readings=readings)
    rows, _ = select_provider_measurements(configuration, start, end, NOW)
    assert [row.energy_mwh for row in rows] == [12.345, 0.031793, 0.0, 0.0]
    assert all(type(row.energy_mwh) is float for row in rows)
