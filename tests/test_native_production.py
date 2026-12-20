from datetime import timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationInput,
    ProductionAction,
    prepare_production_changes,
)
from tests.support.domain import declared_start
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, provider, revert_token, write
from tests.support.production_files import enter_observations
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)


def test_native_shifted_hour_keeps_bounds_originals_and_missing_remainders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10, minutes=30)
    saved = ProductionObservation.objects.create(
        plant=plant,
        configuration=config,
        code_run=config.code_run,
        measurement_basis=config.measurement_basis,
        starts_at=slot,
        ends_at=slot + timedelta(hours=1),
        energy_mwh=Decimal("7.000000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
    ).pk
    result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    rows = result["intervals"]
    correction = next(row for row in rows if row["revision_id"] == saved)
    assert correction["starts_at"] == slot
    assert correction["ends_at"] == slot + timedelta(hours=1)
    assert correction["effective"]["energy_mwh"] == 7
    assert not correction["can_edit"]
    assert correction["edit_unavailable_reason"] == "unsupported_interval"
    assert correction["can_revert"]
    assert [row["starts_at"] for row in correction["provider_originals"]] == [
        start + timedelta(hours=10),
        start + timedelta(hours=11),
    ]
    gaps = [row for row in rows if row["effective"] is None]
    assert [(row["starts_at"], row["ends_at"]) for row in gaps] == [
        (start + timedelta(hours=10), slot),
        (slot + timedelta(hours=1), start + timedelta(hours=12)),
    ]
    assert all(row["can_edit"] for row in gaps)
    assert all(before["ends_at"] == after["starts_at"] for before, after in pairwise(rows))
    assert result["days"][0]["total_mwh"] is None
    write(
        system,
        plant,
        [edit(gaps[0]["starts_at"], 2, minutes=30), edit(gaps[1]["starts_at"], 3, minutes=30)],
    )
    filled = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert filled["days"][0]["complete"]
    assert filled["days"][0]["total_mwh"] == 22 * 26 + 2 + 7 + 3
    assert (
        next(row for row in filled["intervals"] if row["revision_id"] == saved)["effective"][
            "energy_mwh"
        ]
        == 7
    )


def test_half_hours_are_native_and_hour_grid_only_sums_existing_manual_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)
    write(
        system,
        plant,
        [
            edit(slot, 2, minutes=30),
            edit(slot + timedelta(minutes=30), 3, minutes=30, quality="outage"),
        ],
    )
    grid = production_history(plant, start_date=DAY, end_date=DAY)
    assert grid["intervals"][10]["effective"] == {
        "energy_mwh": 5,
        "quality": "mixed",
        "source": "multiple_manual",
        "source_kind": "manual",
        "provisional": False,
        "aggregated": True,
    }
    assert not grid["intervals"][10]["can_edit"]
    native = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    values = [row for row in native["intervals"] if row["effective"] is not None]
    assert [row["effective"]["energy_mwh"] for row in values] == [2, 3]
    assert all(row["can_edit"] for row in values)
    assert all(not row["effective"]["aggregated"] for row in values)


def test_native_writes_refuse_partial_provider_hour_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.errors import DomainError, ErrorCode

    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)))
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    slot = start + timedelta(hours=10)

    def prepare(observations: list[ObservationInput]) -> Any:
        return prepare_production_changes(
            config,
            "MWh",
            [
                edit(
                    o.starts_at,
                    o.energy,
                    minutes=int((o.ends_at - o.starts_at).total_seconds() / 60),
                )
                for o in observations
            ],
            capture_revisions=True,
        )

    first = ObservationInput(slot, slot + timedelta(minutes=30), Decimal(1))
    second = ObservationInput(slot + timedelta(minutes=30), slot + timedelta(hours=1), Decimal(2))
    with pytest.raises(DomainError) as err:
        prepare([first])
    assert err.value.code == ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE
    assert err.value.messages == ["Change both halves of this hour together."]

    assert len(prepare([first, second])) == 2
    following_hour = ObservationInput(
        slot + timedelta(hours=1), slot + timedelta(hours=2), Decimal(3)
    )
    assert len(prepare([first, second, following_hour])) == 3

    # A legacy shifted hour already covering the start of this provider hour lets the second half
    # complete the provider hour.
    from django.utils import timezone as dj_timezone

    from pyracast.plants.production_changes import effective_manual_after_changes

    shifted = ProductionObservation.objects.create(
        plant=plant,
        configuration=config,
        code_run=config.code_run,
        measurement_basis=config.measurement_basis,
        starts_at=slot - timedelta(minutes=30),
        ends_at=slot + timedelta(minutes=30),
        energy_mwh=Decimal("3.000000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
    )
    [prepared_second] = prepare([second])
    assert prepared_second.previous is None
    assert prepared_second.writes
    after = effective_manual_after_changes(
        config, slot, slot + timedelta(hours=1), dj_timezone.now(), [prepared_second]
    )
    assert [(row.starts_at, row.ends_at) for row in after] == [
        (shifted.starts_at, shifted.ends_at),
        (second.starts_at, second.ends_at),
    ]
    [prepared_revert] = prepare_production_changes(
        config,
        "MWh",
        [edit(slot - timedelta(minutes=30), action="revert", minutes=60)],
        capture_revisions=True,
    )
    assert prepared_revert.previous is not None
    assert prepared_revert.previous.pk == shifted.pk
    assert prepared_revert.writes


def test_native_earlier_configuration_correction_is_shown_apart_and_reentry_after_revert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    first = write(system, plant, [edit(start, 2)])["ids"][0]
    tombstone = write(
        system,
        plant,
        [
            edit(
                start,
                revision_id=first,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )["ids"][0]
    restored = write(system, plant, [edit(start, 3, revision_id=tombstone)])["ids"][0]
    assert ProductionObservation.objects.get(pk=restored).supersedes_id == tombstone
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="New",
        ),
    )
    plant.refresh_from_db()
    result = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert result["intervals"][0]["observation"]["id"] == restored
    assert result["intervals"][0]["effective"]["energy_mwh"] == 3
    assert result["intervals"][0]["edit_unavailable_reason"] is None
    assert result["intervals"][0]["other_basis_observations"] == []
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="New",
            measurement_basis="ac_generation",
        ),
    )
    plant.refresh_from_db()
    switched = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert switched["intervals"][0]["observation"] is None
    assert switched["intervals"][0]["effective"] is None
    assert switched["intervals"][0]["edit_unavailable_reason"] is None
    [earlier] = switched["intervals"][0]["other_basis_observations"]
    assert earlier["id"] == restored


@pytest.mark.parametrize(
    ("unit", "changes", "message"),
    [
        ("W", "valid", "Something went wrong"),
        ("MWh", "empty", "Save 1 to 2,000 values"),
        ("MWh", "action", "Something went wrong"),
        ("MWh", "revert", "no entered value to remove"),
        ("MWh", "range", "at most 31 days at a time"),
    ],
)
def test_invalid_batches_fail_at_application_boundary(
    monkeypatch: pytest.MonkeyPatch,
    unit: str,
    changes: str,
    message: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    rows = [edit(start)]
    if changes == "empty":
        rows = []
    elif changes == "action":
        rows = [edit(start, action=cast(ProductionAction, "delete"))]
    elif changes == "revert":
        rows = [edit(start, action="revert")]
    elif changes == "range":
        rows = [edit(start - timedelta(days=31)), edit(start)]
    with pytest.raises(ValidationError, match=message):
        write(system, plant, rows, unit=unit)
    assert not ProductionObservation.objects.exists()


def test_native_api_preview_roundtrip_and_scope_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    base = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/"
    )
    client = Client()
    client.force_login(system.member)
    config = plant.current_configuration_id
    change = {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(minutes=30)).isoformat(),
        "action": "set",
        "expected_revision_id": None,
        "energy": 1250,
        "source": "csv",
    }
    assert (
        client.post(
            base + "changes/",
            {"configuration_id": config, "unit": "kWh", "changes": [change]},
            content_type="application/json",
        ).status_code
        == 200
    )
    native = client.get(
        base,
        {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "native_intervals": "true"},
    )
    assert native.status_code == 200
    assert native.json()["native_intervals"]
    assert native.json()["intervals"][0]["effective"]["energy_mwh"] == 1.25
    missing_energy: dict[str, Any] = {
        "configuration_id": config,
        "unit": "MWh",
        "changes": [
            {
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "expected_revision_id": None,
                "action": "set",
            }
        ],
    }
    assert (
        client.post(base + "changes/", missing_energy, content_type="application/json").status_code
        == 400
    )
    missing_energy["configuration_id"] = 99999999
    missing_energy["changes"][0]["energy"] = 1
    assert (
        client.post(base + "changes/", missing_energy, content_type="application/json").status_code
        == 404
    )


def test_huge_finite_energy_is_refused_at_entry_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    for huge in (Decimal("1000000000"), Decimal("1e308")):
        with pytest.raises(ValidationError, match=r"This value is too large\."):
            write(system, plant, [edit(start, huge)], confirm_implausible=True)


def test_reentry_reads_only_the_live_head_and_can_replace_a_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    original = write(system, plant, [edit(start, 2)])["ids"][0]
    replacement = write(system, plant, [edit(start, 3, revision_id=original)])["ids"][0]

    def enter(energy: float) -> Any:
        return enter_observations(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            configuration_id=plant.current_configuration_id or 0,
            unit="MWh",
            observations=[
                ObservationInput(
                    start, start + timedelta(hours=1), Decimal(str(energy)), source="meter"
                )
            ],
        )

    assert enter(3)["ids"] == [replacement]
    with pytest.raises(ValidationError, match="overlap in time"):
        write(system, plant, [edit(start, 2, minutes=30)])
    write(
        system,
        plant,
        [
            edit(
                start,
                revision_id=replacement,
                action="revert",
                expected_revert_token=revert_token(plant, start),
            )
        ],
    )
    assert enter(3)["created"] == 1


def test_sum_tiled_energy_snaps_to_watt_hour_grid_without_negative_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import math

    from pyracast.plants.compared_hours import compared_hours
    from pyracast.plants.intervals import sum_tiled_energy
    from pyracast.plants.production import native_production_days
    from tests.support.domain import NOW

    assert sum_tiled_energy([0.1, 0.2]) == 0.3
    assert sum_tiled_energy([0.911761875] * 4) == 3.647048
    zero = sum_tiled_energy([-0.0])
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0

    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    h10 = start + timedelta(hours=10)
    write(
        system,
        plant,
        [
            edit(h10, 0.1, minutes=30),
            edit(h10 + timedelta(minutes=30), 0.2, minutes=30),
        ],
    )
    history = production_history(plant, start_date=DAY, end_date=DAY)
    slot = next(row for row in history["intervals"] if row["starts_at"] == h10)
    assert slot["effective"]["energy_mwh"] == 0.3
    day_rows = native_production_days(plant, DAY, DAY, NOW).days[0]
    hours = compared_hours(
        [
            {
                "start": h10.isoformat(),
                "end": (h10 + timedelta(hours=1)).isoformat(),
                "energy_mwh": 0.4,
            }
        ],
        day_rows,
        daylight_only=False,
    )
    assert len(hours) == 1
    assert hours[0].measured_energy_mwh == 0.3

    # Complete covered day whose raw float sum carries an IEEE-754 tail (0.5551280000000001).
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.production_files import import_file

    other_hours = [
        (
            h,
            Decimal("0.031793") + Decimal("0.000008") * h if 8 <= h <= 16 else Decimal("0.000000"),
        )
        for h in range(24)
        if h != 10
    ]
    expected_exact = (
        Decimal("0.100000") + Decimal("0.200000") + sum((v for _, v in other_hours), Decimal(0))
    )
    expected_float = float(expected_exact)
    raw_float_sum = math.fsum([0.1, 0.2, *(float(v) for _, v in other_hours)])
    assert raw_float_sum != expected_float
    assert expected_float == 0.555128
    import_file(
        system,
        plant,
        [
            ObservationInput(
                start + timedelta(hours=h),
                start + timedelta(hours=h + 1),
                value,
                source="meter",
            )
            for h, value in other_hours
        ],
    )
    full_history = production_history(plant, start_date=DAY, end_date=DAY)
    [day_summary] = full_history["days"]
    assert day_summary["date"] == DAY
    assert day_summary["complete"] is True
    assert day_summary["total_mwh"] == expected_float
    full_day_rows = native_production_days(plant, DAY, DAY, NOW).days[0]
    assert full_day_rows.total_mwh == expected_float


def test_native_production_exposes_quarters_gaps_dst_and_stored_empty_day_cadence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from pyracast.plants.models import PlantConfiguration, ProductionObservation
    from pyracast.plants.production import native_production_days
    from tests.support.domain import NOW

    system, plant = make_plant(monkeypatch)
    cfg = plant.current_configuration
    assert cfg is not None
    # Detach weather binding to prove empty-day cadence reads stored production,
    # not weather snapshots.
    PlantConfiguration.objects.filter(pk=cfg.pk).update(binding=None)
    cfg.refresh_from_db()
    assert cfg.binding_id is None

    # Empty plant with no stored production defaults to 24 hourly slots.
    empty_initial = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert len(empty_initial["intervals"]) == 24
    assert all("has_quarters" not in row for row in empty_initial["intervals"])

    # Seed a quarter day with:
    # - hour 8: 3 quarters + 1 missing quarter (08:45-09:00)
    # - hour 9: 2 quarters + 2 missing quarters (09:30-10:00 -> must emit TWO 15m gaps)
    # - hour 10: all 4 quarters missing (must emit FOUR 15m gaps)
    # - all other hours: full 4 quarters
    q = timedelta(minutes=15)
    start, _ = local_day_bounds(DAY, cfg.timezone)
    skipped = {8 * 4 + 3, 9 * 4 + 2, 9 * 4 + 3, 10 * 4, 10 * 4 + 1, 10 * 4 + 2, 10 * 4 + 3}
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=start + i * q,
            ends_at=start + (i + 1) * q,
            energy_mwh=Decimal("0.250000"),
            source="meter",
            recorded_by=system.member,
        )
        for i in range(96)
        if i not in skipped
    )

    hist = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert len(hist["intervals"]) == 96
    assert all("has_quarters" not in row for row in hist["intervals"])
    assert all(row["ends_at"] - row["starts_at"] == q for row in hist["intervals"])
    assert all(row["can_edit"] for row in hist["intervals"])
    missing_indices = [i for i, row in enumerate(hist["intervals"]) if row["effective"] is None]
    assert set(missing_indices) == skipped

    native_day = native_production_days(plant, DAY, DAY, NOW).days[0]
    assert len(native_day.slots) == 96
    assert all(slot.ends_at - slot.starts_at == q for slot in native_day.slots)

    # Empty day 5 days after the quarter day (still with binding_id=None) offers 96 quarter slots!
    later_empty_day = DAY + timedelta(days=5)
    later = production_history(
        plant, start_date=later_empty_day, end_date=later_empty_day, native_intervals=True
    )
    assert len(later["intervals"]) == 96
    assert all(row["ends_at"] - row["starts_at"] == q for row in later["intervals"])

    # When a newer 60m provider reading arrives after the quarter day, an empty day offers
    # 24 hourly slots.
    conn = provider(system, plant)
    plant.refresh_from_db()
    cfg = plant.current_configuration
    assert cfg is not None
    # Fill the remaining 7 skipped quarters on DAY so latest manual is DAY 24:00
    # (masking DAY provider).
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=start + i * q,
            ends_at=start + (i + 1) * q,
            energy_mwh=Decimal("0.250000"),
            source="meter",
            recorded_by=system.member,
        )
        for i in sorted(skipped)
    )
    # Provider reading on DAY (same hour tie): manual quarters mask provider,
    # so empty day stays 96 quarters.
    acquisition((cfg, conn), values=["1.0"] * 24)
    tie_empty = production_history(
        plant, start_date=later_empty_day, end_date=later_empty_day, native_intervals=True
    )
    assert len(tie_empty["intervals"]) == 96

    # Provider reading on DAY + 1 (strictly newer than manual quarters):
    # empty day becomes 24 hourly slots.
    acquisition((cfg, conn), day=DAY + timedelta(days=1), values=["1.0"] * 24)
    after_provider = production_history(
        plant, start_date=later_empty_day, end_date=later_empty_day, native_intervals=True
    )
    assert len(after_provider["intervals"]) == 24

    # Same-day partial provider reading ending earlier than a manual 15m quarter,
    # plus a later empty provider snapshot: manual quarter still determines 15m cadence.
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=start + timedelta(days=2, hours=14),
        ends_at=start + timedelta(days=2, hours=14, minutes=15),
        energy_mwh=Decimal("0.250000"),
        source="meter",
        recorded_by=system.member,
    )
    acquisition((cfg, conn), day=DAY + timedelta(days=2), values=["1.0"] * 12)
    acquisition((cfg, conn), day=DAY + timedelta(days=3), values=[])
    assert (
        len(
            production_history(
                plant,
                start_date=later_empty_day,
                end_date=later_empty_day,
                native_intervals=True,
            )["intervals"]
        )
        == 96
    )

    # Exercise _slots skipping a pre-window row that ends before the requested day start.
    from pyracast.plants.measurements import Measurement, latest_stored_interval_minutes
    from pyracast.plants.production import _slots
    from tests.support.metering import connect

    pre_window = Measurement(
        starts_at=start - timedelta(hours=1),
        ends_at=start,
        energy_mwh=1.0,
        quality="valid",
        source="meter",
        pk=None,
        recorded_at=start,
    )
    assert len(_slots([pre_window], start, start + timedelta(hours=2), 60, True)) == 2

    # Exercise code_run > 0 (active run masking pre-meter run-0) and None configuration fallback.
    assert latest_stored_interval_minutes(None, NOW) == 60
    connect(plant, system.admin)
    plant.refresh_from_db()
    cfg = plant.current_configuration
    assert cfg is not None
    assert cfg.code_run > 0
    assert latest_stored_interval_minutes(cfg, NOW) == 15
    ProductionObservation.objects.create(
        plant=plant,
        configuration=cfg,
        code_run=cfg.code_run,
        measurement_basis=cfg.measurement_basis,
        starts_at=start + timedelta(days=3, hours=10),
        ends_at=start + timedelta(days=3, hours=11),
        energy_mwh=Decimal("1.000000"),
        source="operator",
        recorded_by=system.member,
    )
    assert latest_stored_interval_minutes(cfg, NOW) == 60

    # DST quarter counts: Europe/Berlin (92 spring-forward, 100 fall-back)
    # and Antarctica/Troll (104).
    for tz_name, dst_day, expected_count in (
        ("Europe/Berlin", date(2026, 3, 29), 92),
        ("Europe/Berlin", date(2026, 10, 25), 100),
        ("Antarctica/Troll", date(2026, 10, 25), 104),
    ):
        PlantConfiguration.objects.filter(pk=cfg.pk).update(timezone=tz_name)
        plant.refresh_from_db()
        cfg.refresh_from_db()
        dst_start, dst_end = local_day_bounds(dst_day, tz_name)
        total_quarters = int((dst_end - dst_start) // q)
        assert total_quarters == expected_count
        ProductionObservation.objects.filter(
            plant=plant, starts_at__gte=dst_start, starts_at__lt=dst_end
        ).delete()
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=plant,
                configuration=cfg,
                code_run=cfg.code_run,
                measurement_basis=cfg.measurement_basis,
                starts_at=dst_start + i * q,
                ends_at=dst_start + (i + 1) * q,
                energy_mwh=Decimal("0.250000"),
                source="meter",
                recorded_by=system.member,
            )
            for i in range(total_quarters)
        )
        dst_hist = production_history(
            plant, start_date=dst_day, end_date=dst_day, native_intervals=True
        )
        assert len(dst_hist["intervals"]) == expected_count
        dst_native = native_production_days(plant, dst_day, dst_day, NOW).days[0]
        assert len(dst_native.slots) == expected_count


def test_empty_day_cadence_skips_withdrawn_snapshot_days_and_bounds_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, datetime

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.epias import TIMEZONE as EPIAS_ZONE
    from pyracast.metering.models import (
        EpiasCollectionJob,
        EpiasSnapshot,
        EpiasSourceKind,
        MeterPeriod,
        MeterRequirement,
        MeterSubscription,
    )
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.plants.measurements import latest_stored_interval_minutes
    from tests.support.job_states import seed_completed_meter_history
    from tests.support.meter_periods import Meter, attach
    from tests.support.provisional_measurements import hourly_readings

    check_now = datetime(2026, 11, 25, 12, tzinfo=EPIAS_ZONE)

    def seed_and_withdraw_days(
        plant_admin: Any,
        config: Any,
        conn: Any,
        days: list[date],
        *,
        withdraw_all: bool,
        tag: str,
    ) -> None:
        collection = MeterSubscription.objects.get(
            connection=conn, source_kind=EpiasSourceKind.REALTIME_GENERATION
        ).collection
        reqs: list[MeterRequirement] = []
        for target_day in days:
            _, period_end = local_day_bounds(target_day, str(EPIAS_ZONE))
            period, _ = MeterPeriod.objects.get_or_create(
                collection=collection,
                period_start=target_day,
                period_end=target_day,
            )
            reqs.append(
                MeterRequirement.objects.create(
                    period=period,
                    check_key=f"{tag}:{target_day.isoformat()}",
                    reason="initial",
                    background=False,
                    scheduled_for=period_end + timedelta(hours=1),
                    available_at=period_end + timedelta(hours=1),
                )
            )
        completed = seed_completed_meter_history(reqs, now=check_now - timedelta(hours=2))
        identity = {"id": conn.provider_plant_id, "eic": conn.eic, "name": conn.name}
        for target_day, req in zip(days, completed, strict=True):
            assert req.receipt is not None
            assert req.receipt.edition is not None
            ed = req.receipt.edition
            _, day_end = local_day_bounds(target_day, str(EPIAS_ZONE))
            stamp = day_end + timedelta(hours=2)
            job = EpiasCollectionJob.objects.create(
                plant_id=conn.plant_id,
                connection=conn,
                configuration=config,
                connection_revision=conn.revision,
                provider_plant=identity,
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                target_date=target_day,
                scheduled_for=stamp,
                available_at=stamp,
                status="succeeded",
            )
            EpiasSnapshot.objects.create(
                job=job,
                attempt=1,
                connection=conn,
                configuration=config,
                meter_publication=ed.publication,
                target_date=target_day,
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                provider_plant=identity,
                collected_at=stamp,
                available_at=stamp,
                readings=hourly_readings(["1.0"] * 24, target_day),
                raw_payload={},
                content_sha256="a" * 64,
            )
            if withdraw_all:
                withdraw_meter_edition(
                    plant_admin.pk,
                    edition_id=ed.pk,
                    expected_content_sha256=ed.content_sha256,
                    starts_at=ed.period_start,
                    ends_at=ed.period_end,
                    notice_reference=f"{tag}-{req.pk}",
                    notice_sha256="b" * 64,
                    reason="Recalled",
                    now=check_now - timedelta(hours=1),
                )

    # (1) Manual quarters on DAY masking same-day provider reading win the tie, and a newer
    # withdrawn snapshot day (DAY + 1) yields no effective rows so cadence stays 15 minutes.
    system, plant = make_plant(monkeypatch, label="cadence-withdrawn")
    conn = attach(monkeypatch, plant, system.admin, check_now - timedelta(days=30), Meter())
    plant.refresh_from_db()
    cfg = plant.current_configuration
    assert cfg is not None
    q = timedelta(minutes=15)
    start, _ = local_day_bounds(DAY, cfg.timezone)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=cfg,
            code_run=cfg.code_run,
            measurement_basis=cfg.measurement_basis,
            starts_at=start + i * q,
            ends_at=start + (i + 1) * q,
            energy_mwh=Decimal("0.250000"),
            source="meter",
            recorded_by=system.member,
        )
        for i in range(96)
    )
    seed_and_withdraw_days(system.admin, cfg, conn, [DAY], withdraw_all=False, tag="tie")
    seed_and_withdraw_days(
        system.admin, cfg, conn, [DAY + timedelta(days=1)], withdraw_all=True, tag="empty1"
    )
    assert EpiasSnapshot.objects.filter(connection=conn).count() == 2
    assert latest_stored_interval_minutes(cfg, check_now) == 15

    # (2) A plant with many newest withdrawn snapshot days costs a bounded number of SQL queries
    # that does not grow with the count of empty snapshot days.
    system2, plant2 = make_plant(monkeypatch, label="cadence-bounded")
    conn2 = attach(
        monkeypatch,
        plant2,
        system2.admin,
        check_now - timedelta(days=30),
        Meter(code="40W000000000999R", realtime=99),
    )
    plant2.refresh_from_db()
    cfg2 = plant2.current_configuration
    assert cfg2 is not None
    seed_and_withdraw_days(
        system2.admin,
        cfg2,
        conn2,
        [DAY + timedelta(days=i) for i in range(1, 11)],
        withdraw_all=True,
        tag="batch1",
    )
    assert EpiasSnapshot.objects.filter(connection=conn2).count() == 10
    with CaptureQueriesContext(connection) as queries_10:
        assert latest_stored_interval_minutes(cfg2, check_now) == 60
    seed_and_withdraw_days(
        system2.admin,
        cfg2,
        conn2,
        [DAY + timedelta(days=i) for i in range(11, 21)],
        withdraw_all=True,
        tag="batch2",
    )
    assert EpiasSnapshot.objects.filter(connection=conn2).count() == 20
    with CaptureQueriesContext(connection) as queries_20:
        assert latest_stored_interval_minutes(cfg2, check_now) == 60
    assert len(queries_20) == len(queries_10)
