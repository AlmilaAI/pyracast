from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.errors import ForbiddenError
from pyracast.links.accounts import revoke
from pyracast.links.contract import Total
from pyracast.links.hours import comparison_hours, record_use
from pyracast.links.models import Device, HourUse, LinkedHour, SourceAccount, SourceGrant
from pyracast.links.schedule import Task
from pyracast.links.storage import _site_result
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.inputs import (
    SharedWork,
    WeatherSite,
    has_complete_pre_exclusion_meter_pin,
    prepare,
    recorded_call,
    recorded_inputs_match,
)
from pyracast.method_forecasts.issue import compute_rows
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import current_capacity
from pyracast.plants.measurement_policy import (
    LEGACY_MEASUREMENT_POLICY,
    LINKED_POLICY,
    MEASUREMENT_POLICY,
    V3_MEASUREMENT_POLICY,
)
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import MeasurementBasis, MethodIssue, Plant, PlantMethodFacts
from pyracast.trash import purge_expired, trash_region
from tests.support.clouded_morning import clouded_plant
from tests.support.concurrency import behind_open_transaction
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    make_tracker_site,
    run_morning_schedule,
)
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
STAMP = REFERENCE - HOUR
START = datetime(2026, 12, 8, 9, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def _grant(plant: Plant, code: str) -> SourceGrant:
    account, _ = SourceAccount.objects.get_or_create(maker="test", host="test", username="test")
    grant = SourceGrant.objects.create(
        account=account, plant=plant, external_id=code, granted_at=timezone.now()
    )
    Device.objects.create(
        grant=grant,
        external_id=code,
        serial=code,
        kind="meter",
        point="grid",
        first_seen=timezone.now(),
        last_seen=timezone.now(),
    )
    return grant


def _site(plant: Plant) -> WeatherSite:
    return past_weather_site(
        plant,
        PlantMethodFacts.objects.get(plant=plant),
        current_capacity(plant.pk),
        REFERENCE,
        Mode.PAID,
        MeasurementBasis.NET_EXPORT,
    )


def _enable(
    user: User, plant: Plant, *grants: SourceGrant, minutes: int = 60, start: datetime = START
) -> int:
    return record_use(
        Member(user),
        plant.region.tenant_id,
        plant.pk,
        basis=MeasurementBasis.NET_EXPORT,
        grant_ids=tuple(g.pk for g in grants),
        minutes=minutes,
        starts_at=start,
    ).pk


@transaction.atomic
def _reading(grant: SourceGrant, value: int | None, at: datetime = START) -> None:
    _site_result(
        Task("hourly", (grant,), at, at.isoformat()),
        [Total(grant.external_id, at, None, None if value is None else Decimal(value * 1000), {})],
        timezone.now(),
        5,
    )


@pytest.fixture
def linked(monkeypatch: pytest.MonkeyPatch) -> tuple[User, Plant, SourceGrant]:
    monkeypatch.setattr(timezone, "now", lambda: STAMP)
    user, _, _, _, plant = make_tracker_site(label="one", first_day=TODAY - 5 * DAY)
    return user, plant, _grant(plant, "a")


def _bytes(row: MethodIssue) -> bytes:
    return canonical_json([row.inputs, row.steps, row.payloads, row.stages]).encode()


def test_legacy_fresh_and_recorded_bytes(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    user, plant = clouded_plant(monkeypatch, settings, 45, last_read=TODAY - 3 * DAY)
    run_morning_schedule(plant, monkeypatch)
    site = _site(plant)
    configuration = plant.current_configuration
    assert configuration
    as_of = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)

    def fresh(policy: str) -> list[MethodIssue]:
        prepared = prepare(
            site,
            as_of,
            {},
            target_days=(TODAY, TOMORROW, AFTER),
            measurement_selection_policy=policy,
        )
        return compute_rows(site, configuration, prepared, lambda: 0.0)

    policies = (LEGACY_MEASUREMENT_POLICY, V3_MEASUREMENT_POLICY, MEASUREMENT_POLICY)
    before = {policy: fresh(policy) for policy in policies}
    grant = _grant(plant, "a")
    _reading(grant, 7)
    default = prepare(site, as_of, {}, target_days=(TODAY, TOMORROW, AFTER))
    assert default.manifest["measurement_selection_policy"] == MEASUREMENT_POLICY
    assert not default.manifest.get("linked_hours")
    assert list(map(_bytes, compute_rows(site, configuration, default, lambda: 0.0))) == list(
        map(_bytes, before[MEASUREMENT_POLICY])
    )
    _enable(user, plant, grant)
    linked = prepare(site, as_of, {}, target_days=(TODAY, TOMORROW, AFTER))
    assert linked.manifest["measurement_selection_policy"] == LINKED_POLICY
    for policy, rows in before.items():
        assert len(rows) == 3
        assert all(row.steps for row in rows)
        assert list(map(_bytes, fresh(policy))) == list(map(_bytes, rows))
    before[LINKED_POLICY] = compute_rows(site, configuration, linked, lambda: 0.0)
    revoke(grant.pk)
    for rows in before.values():
        for row in rows:
            call = recorded_call(row)
            prepared = call.prepare()
            assert recorded_inputs_match(row, prepared)
            replayed = compute_rows(
                site, configuration, prepared, lambda: 0.0, recorded=call.calculation
            )
            assert _bytes(next(r for r in replayed if r.target_date == row.target_date)) == _bytes(
                row
            )


def test_whole_plant_revision_and_replay(linked: tuple[User, Plant, SourceGrant]) -> None:
    user, plant, first = linked
    second = _grant(plant, "b")
    _reading(first, 3)
    _enable(user, plant, first, second)
    site = _site(plant)
    work = SharedWork()

    def read() -> MethodIssue:
        configuration = plant.current_configuration
        assert configuration
        prepared = prepare(site, REFERENCE, {}, shared=work)
        assert prepared.manifest["measurement_selection_policy"] == LINKED_POLICY
        return compute_rows(site, configuration, prepared, lambda: 0.0)[0]

    missing = read()
    _reading(second, 0)
    complete = read()
    _reading(first, None)
    withdrawn = read()
    _reading(first, 3)
    restored = read()
    assert complete.inputs["linked_hours"] != restored.inputs["linked_hours"]
    assert missing.inputs["linked_hours"] != withdrawn.inputs["linked_hours"]
    assert not select_plant_meter(plant, START, START + HOUR, REFERENCE)[0]
    revoke(second.pk)
    assert not prepare(site, REFERENCE, {}, shared=work).meter
    for row, values in [(missing, []), (complete, [3]), (withdrawn, []), (restored, [3])]:
        assert has_complete_pre_exclusion_meter_pin(row)
        prepared = recorded_call(row).prepare(shared=work)
        assert [m.energy_mwh for m in prepared.meter_sources] == values
        assert recorded_inputs_match(row, prepared)
    LinkedHour.objects.get(grant=first, revision=2, basis="export").delete()
    with pytest.raises(ValueError, match="Missing linked hour"):
        recorded_call(withdrawn).prepare()


def test_all_four_quarters_are_required(linked: tuple[User, Plant, SourceGrant]) -> None:
    user, plant, grant = linked
    _enable(user, plant, grant, minutes=15)
    _reading(grant, 17)
    site = _site(plant)
    for index, value in enumerate((0, 1, 2, 3, None)):
        LinkedHour.objects.create(
            grant=grant,
            basis="export",
            minutes=15,
            start=START + index % 4 * QUARTER,
            reported=int(value is not None),
            expected=1,
            mwh=value,
            arrived_at=STAMP,
            quality="complete" if value is not None else "incomplete",
            revision=1 + index // 4,
            available_at=STAMP,
        )
        rows = prepare(site, REFERENCE, {}).meter_sources
        assert [m.energy_mwh for m in rows] == ([6] if index == 3 else [])


def test_late_commit_with_a_lower_id(linked: tuple[User, Plant, SourceGrant]) -> None:
    user, plant, first = linked
    second = _grant(plant, "b")
    _enable(user, plant, first, second)
    site, work = _site(plant), SharedWork()

    def earlier() -> None:
        _reading(second, 2)
        assert not prepare(site, REFERENCE, {}, shared=work).meter

    behind_open_transaction(lambda: _reading(first, 1), earlier, expect_waiter="returns")
    assert [m.energy_mwh for m in prepare(site, REFERENCE, {}, shared=work).meter_sources] == [3]


def test_lost_access_and_changed_equipment_need_new_decisions(
    linked: tuple[User, Plant, SourceGrant], monkeypatch: pytest.MonkeyPatch
) -> None:
    user, plant, grant = linked
    _reading(grant, 3)
    _enable(user, plant, grant)
    site = _site(plant)
    work = SharedWork()

    def used() -> bool:
        return bool(prepare(site, REFERENCE, {}, shared=work).meter)

    assert used()
    later = STAMP + QUARTER
    SourceAccount.objects.filter(pk=grant.account_id).update(lost_at=later)
    assert not used()
    SourceAccount.objects.filter(pk=grant.account_id).update(lost_at=None)
    SourceGrant.objects.filter(pk=grant.pk).update(repaired_at=later)
    assert not used()
    monkeypatch.setattr(timezone, "now", lambda: later)
    _enable(user, plant, grant)
    assert used()
    Device.objects.filter(grant=grant).update(serial="replacement")
    assert not used()


def test_decisions_are_scoped_frozen_and_purged(linked: tuple[User, Plant, SourceGrant]) -> None:
    user, plant, grant = linked
    other, _, _, _, neighbor = make_tracker_site(label="other")
    foreign = _grant(neighbor, "b")
    with pytest.raises(ForbiddenError):
        _enable(other, plant, grant)
    with pytest.raises(ValueError, match="Unavailable linked grants"):
        _enable(user, plant, foreign)
    pk = _enable(user, plant, grant)

    with pytest.raises(IntegrityError), transaction.atomic():
        HourUse.objects.filter(pk=pk).update(minutes=15)
    remaining = _enable(other, neighbor, foreign)
    trash_region(Member(user), plant.region.tenant_id, plant.region_id)
    assert purge_expired(REFERENCE + 40 * DAY)["plants"] == 1
    assert list(HourUse.objects.values_list("pk", flat=True)) == [remaining]


@pytest.mark.parametrize("disconnect", [True, False])
def test_publication_rechecks_the_grants_and_their_revisions(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, disconnect: bool
) -> None:
    from pyracast.method_forecasts import runtime

    user, plant = clouded_plant(monkeypatch, settings, 45, last_read=TODAY - 3 * DAY)
    grant = _grant(plant, "a")
    _reading(grant, 7)
    _enable(user, plant, grant)
    computed: list[MethodIssue] = []

    store = runtime._store

    def during_publication(
        lease: runtime.Lease, rows: list[MethodIssue], attempt: runtime.CheckAttempt
    ) -> None:
        if computed or not rows:
            store(lease, rows, attempt)
            return
        computed.extend(rows)
        assert "linked_hours" in rows[0].inputs
        behind_open_transaction(
            lambda: revoke(grant.pk) if disconnect else _reading(grant, None),
            lambda: store(lease, rows, attempt),
            expect_waiter="blocks",
        )

    monkeypatch.setattr(runtime, "_store", during_publication)
    run_morning_schedule(plant, monkeypatch)
    stored = list(MethodIssue.objects.filter(plant=plant))
    assert len(stored) == 3
    for row in stored:
        assert ("linked_hours" in row.inputs) != disconnect
        assert row.inputs.get("linked_hours") != computed[0].inputs["linked_hours"]
        assert recorded_inputs_match(row, recorded_call(row).prepare())


def test_linked_comparison_and_export_stop_when_market_readings_exist(
    series_reads: SeriesReads,
) -> None:
    from io import BytesIO

    from django.utils.translation import override
    from openpyxl import load_workbook

    from pyracast.method_forecasts.other_figure import current_outage_figure
    from pyracast.plants.comparison_workbook import comparison_workbook
    from pyracast.plants.performance import ComparisonResult, plant_production_comparison
    from pyracast.plants.plant_export import plant_export_data
    from tests.support.meter_periods import meter_source
    from tests.support.provisional_measurements import acquisition

    user, plant = series_reads.system.member, series_reads.plant
    configuration = plant.current_configuration
    assert configuration
    grant = _grant(plant, "a")
    day = local_day(-2)
    start = START.replace(year=day.year, month=day.month, day=day.day)
    _reading(grant, 7, start)
    _enable(user, plant, grant, start=start)
    series_reads.issue(-2, power_mw=9)
    scope = (Member(user), plant.region.tenant_id, plant.region_id, plant.pk)

    def comparison() -> ComparisonResult:
        return plant_production_comparison(
            *scope, linked_reader=comparison_hours, start_date=day, end_date=day
        )

    score = comparison()
    assert score.days[0].production_sources == {"linked"}
    assert score.days[0].compared_production_mwh == 7
    with override("en"):
        book = load_workbook(BytesIO(comparison_workbook(score)))
    try:
        assert ("Production", "Production data connection") in [
            row[:2] for row in book.worksheets[-1].values
        ]
    finally:
        book.close()
    result = plant_export_data(*scope, linked_reader=comparison_hours, replay=current_outage_figure)
    assert [
        hour.actual_mwh
        for exported in result.days
        for hour in exported.intervals
        if hour.actual_mwh is not None
    ] == [7]
    acquisition((configuration, meter_source(plant, user)), day=day - DAY)
    after = comparison().days[0]
    assert not after.production_sources
    assert after.compared_production_mwh is None
    assert not prepare(_site(plant), REFERENCE, {}).manifest.get("linked_hours")


def test_inverter_coverage_and_capacity_confirmation(
    linked: tuple[User, Plant, SourceGrant],
) -> None:
    from dataclasses import replace

    from pyracast.links.models import DeviceDay
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.plant_operations import set_plant_inverter

    user, plant, grant = linked
    ac = MeasurementBasis.AC_GENERATION
    set_plant_inverter(plant, 80)
    plant = revise_plant(
        Member(user),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        PlantParameters(plant.name, TODAY - 5 * DAY, ac),
    )
    devices = [
        Device.objects.create(
            grant=grant,
            external_id=name,
            serial=name,
            kind="inverter",
            point="inverter",
            first_seen=STAMP,
            last_seen=STAMP,
            rated_kw=kw,
        )
        for name, kw in (("left", 40_000), ("right", 38_400))
    ]

    def confirm(accepted: bool = False) -> HourUse:
        return record_use(
            Member(user),
            plant.region.tenant_id,
            plant.pk,
            basis=ac,
            grant_ids=(grant.pk,),
            minutes=60,
            starts_at=START,
            capacity_confirmed=accepted,
        )

    with pytest.raises(ValueError, match="measurement scope"):
        _enable(user, plant, grant)
    assert confirm().expected == [2]
    Device.objects.filter(pk=devices[1].pk).update(rated_kw=38_399)
    with pytest.raises(ValueError, match="Confirm the inverter"):
        confirm()
    use = confirm(True)
    task = Task("hourly", (grant,), START, START.isoformat())
    totals = [Total(grant.external_id, START, Decimal(3000), Decimal(9000), {})]
    site = replace(_site(plant), measurement_basis=ac)
    for index, device in enumerate(devices):
        DeviceDay.objects.create(
            device=device,
            quantity="power_kw",
            unit="kW",
            step=5,
            day=START.date(),
            values=[1.0] * 288,
            arrived_at=STAMP,
        )
        _site_result(task, totals, STAMP, 5)
        prepared = prepare(site, REFERENCE, {})
        assert [m.energy_mwh for m in prepared.meter_sources] == ([] if not index else [3])
    configuration = plant.current_configuration
    assert configuration
    row = compute_rows(site, configuration, prepared, lambda: 0.0)[0]
    assert row.inputs["linked_hours"]["decision"] == use.pk
    revoke(grant.pk)
    assert has_complete_pre_exclusion_meter_pin(row)
    assert recorded_inputs_match(row, recorded_call(row).prepare())
    del row.inputs["linked_hours"]
    with pytest.raises(ValueError, match="Missing linked"):
        recorded_call(row)


def test_pinned_gaps_and_manual_mask_across_the_cutoff(
    linked: tuple[User, Plant, SourceGrant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.models import ProductionObservation

    user, plant, grant = linked
    configuration = plant.current_configuration
    assert configuration
    _reading(grant, 3)
    _reading(grant, 4, START + 2 * HOUR)
    _enable(user, plant, grant)
    site = _site(plant)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + HOUR)
    _reading(grant, None)
    monkeypatch.setattr(timezone, "now", lambda: STAMP)
    ProductionObservation.objects.create(
        configuration=configuration,
        plant=plant,
        measurement_basis=configuration.measurement_basis,
        recorded_by=user,
        source="file",
        starts_at=START + 2 * HOUR,
        ends_at=START + 2 * HOUR + QUARTER,
        energy_mwh=5,
        quality="valid",
    )
    old = prepare(site, REFERENCE, {})
    assert [(r.starts_at, r.energy_mwh) for r in old.meter_sources] == [(START, 3)]
    row = compute_rows(site, configuration, old, lambda: 0.0)[0]
    ids = row.inputs["linked_hours"]["ids"]
    assert ids[1] == [None]
    assert ids[2][0] is not None
    assert not prepare(site, REFERENCE, {}, meter_known_by=REFERENCE + HOUR).meter
    _reading(grant, 2, START + HOUR)
    assert [m.energy_mwh for m in recorded_call(row).prepare().meter_sources] == [3]
    _enable(user, plant)
    assert (
        prepare(site, REFERENCE, {}).manifest["measurement_selection_policy"] == MEASUREMENT_POLICY
    )


def test_past_pass_cuts_the_pins_with_the_window(linked: tuple[User, Plant, SourceGrant]) -> None:
    from dataclasses import replace

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.method_forecasts.pass_work import PassWork

    user, plant, grant = linked
    _reading(grant, 5)
    _reading(grant, 8, START + DAY)
    _enable(user, plant, grant)
    site = _site(plant)
    earlier = replace(site, slot=site.slot - DAY)
    work = PassWork(plant.pk)
    with CaptureQueriesContext(connection) as reads:
        full = prepare(site, REFERENCE, {}, meter_known_by=REFERENCE, shared=work)
        cut = prepare(earlier, REFERENCE, {}, meter_known_by=REFERENCE, shared=work)
    assert sum("links_linkedhour" in q["sql"] for q in reads) == 1
    assert [r.energy_mwh for r in full.meter_sources] == [5, 8]
    assert [r.energy_mwh for r in cut.meter_sources] == [5]
    alone = prepare(earlier, REFERENCE, {}, meter_known_by=REFERENCE)
    assert cut.manifest["linked_hours"] == alone.manifest["linked_hours"]


def test_v5_precedence_keeps_epias_snapshots_separate(series_reads: SeriesReads) -> None:
    from pyracast.plants.measurements import select_configuration_meter
    from tests.support.meter_periods import meter_source
    from tests.support.provisional_measurements import acquisition

    plant, user = series_reads.plant, series_reads.system.member
    configuration = plant.current_configuration
    assert configuration
    day = local_day(-2)
    start = START.replace(year=day.year, month=day.month, day=day.day)
    grant = _grant(plant, "a")
    _reading(grant, 7, start)
    _enable(user, plant, grant, start=start)
    now = timezone.now()
    linked = comparison_hours(configuration, start, start + HOUR, now)
    source = configuration, meter_source(plant, user)

    def selected() -> list[tuple[float, str]]:
        rows, _ = select_configuration_meter(
            [configuration],
            start,
            start + HOUR,
            now,
            policy=LINKED_POLICY,
            linked=linked,
        )
        return [(row.energy_mwh, row.source) for row in rows]

    acquisition(source, day=day, values=["3"] * 24)
    assert selected() == [(7, "linked")]
    acquisition(source, "settlement_injection", day=day, values=["4"] * 24)
    assert selected() == [(4, "settlement_injection")]
    series_reads.meter(-2, 5)
    assert selected() == [(5, "meter")]
