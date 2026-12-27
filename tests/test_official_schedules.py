from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, close_old_connections, connection
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.epias import (
    TIMEZONE,
    EpiasClient,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.errors import ForbiddenError
from pyracast.metering import market_admission, official_schedules
from pyracast.metering.models import (
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedule_publication import validated_plan_publication
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    collect_official_schedule,
    configure_official_schedule,
    official_schedule_configured,
    official_schedule_hours,
    read_official_schedule,
    revoke_official_schedule,
)
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.regions.models import Region
from pyracast.trash import purge_expired
from tests.support.account_sessions import elsewhere
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, System
from tests.support.official_schedule import permit_without_job_lease, single_page_kgup_day
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2025, 12, 2)
START = datetime(2025, 12, 1, 21, tzinfo=UTC)
END = START + timedelta(days=1)
FIRST = OfficialScheduleUnitInput(31, 841, "40W000000000841Z")
SECOND = OfficialScheduleUnitInput(31, 842, "40W000000000842Z")
REPLACEMENT = OfficialScheduleUnitInput(35, 941, FIRST.uevcb_eic)


class ScheduleProvider(EpiasClient):
    def __init__(self, units: tuple[OfficialScheduleUnitInput, ...] = (FIRST, SECOND)) -> None:
        self.units = units
        self.values = {FIRST.uevcb_id: Decimal("1.375"), SECOND.uevcb_id: Decimal("2.750")}
        self.requests: list[tuple[int, int, date]] = []
        self.catalogs: list[tuple[int, date]] = []
        self.retrieved_at = NOW
        self.revision: str | None = None
        self.arrive: Callable[[], None] = lambda: None
        self.catalog_arrive: Callable[[], None] = lambda: None
        self.name = "Confirmed unit"
        self.response_unit: int | None = None
        self.present: set[int] | None = None
        self.partial: int | None = None

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert not connection.in_atomic_block
        self.catalogs.append((organization_id, target_date))
        self.catalog_arrive()
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, self.name)
            for unit in self.units
            if unit.organization_id == organization_id
        )

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        assert not connection.in_atomic_block
        self.requests.append((organization_id, uevcb_id, target_date))
        self.arrive()
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        count = 1 if self.partial == uevcb_id else 24
        hours = tuple(
            OfficialKgupHour(start + timedelta(hours=i), self.values.get(uevcb_id, Decimal("0")))
            for i in range(count)
            if self.present is None or uevcb_id in self.present
        )
        return single_page_kgup_day(
            organization_id,
            self.response_unit or uevcb_id,
            target_date,
            self.retrieved_at,
            hours,
            revision=self.revision,
        )


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    return make_plant(monkeypatch)


def configure(
    site: tuple[System, Plant],
    provider: ScheduleProvider,
    *,
    units: tuple[OfficialScheduleUnitInput, ...] = (FIRST,),
    starts_on: date = DAY,
    ends_before: date | None = None,
    measurement_basis: MeasurementBasis | None = MeasurementBasis.NET_EXPORT,
) -> OfficialScheduleMapping:
    system, plant = site
    return configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=starts_on,
        ends_before=ends_before,
        units=units,
        measurement_basis=measurement_basis,
        client=provider,
    )


def test_explicit_date_scoped_configuration_checks_authority_and_uses_new_unit_for_later_days(
    site: tuple[System, Plant],
) -> None:
    system, plant = site
    provider = ScheduleProvider()
    assert not official_schedule_configured(plant)
    with pytest.raises(ForbiddenError):
        configure_official_schedule(
            plant.pk,
            actor=system.member,
            starts_on=DAY,
            ends_before=None,
            units=(FIRST,),
            client=provider,
        )
    assert provider.catalogs == []
    mapping = configure(site, provider)
    assert mapping.configured_by_id == system.admin.pk
    assert mapping.units.get().name == "Confirmed unit"
    assert official_schedule_configured(plant)
    assert configure(site, provider).pk == mapping.pk
    with pytest.raises(EpiasError, match="epias_schedule_mapping_overlap"):
        configure(site, provider, measurement_basis=MeasurementBasis.AC_GENERATION)
    assert collect_official_schedule(mapping.pk, DAY, client=provider)
    next_day = DAY + timedelta(days=1)
    changed = configure(
        site,
        ScheduleProvider((REPLACEMENT,)),
        units=(REPLACEMENT,),
        starts_on=next_day,
        measurement_basis=None,
    )
    mapping.refresh_from_db()
    assert mapping.ends_before == next_day
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
        collect_official_schedule(mapping.pk, next_day, client=provider)
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
        collect_official_schedule(changed.pk, DAY, client=provider)
    assert collect_official_schedule(changed.pk, next_day, client=ScheduleProvider((REPLACEMENT,)))
    hours = official_schedule_hours(plant, START, END + timedelta(days=1))
    assert len(hours) == 48
    assert (hours[0].mapping_id, hours[0].measurement_basis) == (
        mapping.pk,
        MeasurementBasis.NET_EXPORT,
    )
    assert (hours[24].mapping_id, hours[24].measurement_basis) == (changed.pk, None)
    assert hours[24].planned_mwh == Decimal("0")
    with pytest.raises(ForbiddenError):
        revoke_official_schedule(changed.pk, actor=system.member)
    assert revoke_official_schedule(changed.pk, actor=system.admin)
    assert not revoke_official_schedule(changed.pk, actor=system.admin)
    assert not revoke_official_schedule(90_000_001, actor=system.admin)
    assert len(official_schedule_hours(plant, START, END + timedelta(days=1))) == 24
    assert OfficialScheduleSnapshot.objects.filter(mapping=changed).exists()


def test_multi_unit_publication_requires_common_proof_through_corrections_and_reversion(
    site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    _, plant = site
    provider = ScheduleProvider()
    provider.revision = "first"
    original = provider.first_kgup
    editions: dict[int, str | None] = {}

    def response(
        org: int, unit: int, day: date, *, deadline: float | None = None
    ) -> OfficialKgupDay:
        result = original(org, unit, day, deadline=deadline)
        return replace(
            result,
            provider_revision_token=editions.get(unit, result.provider_revision_token),
        )

    monkeypatch.setattr(provider, "first_kgup", response)
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    mapping = configure(site, provider, units=(SECOND, FIRST))
    first = collect_official_schedule(mapping.pk, DAY, client=provider)
    assert first is not None
    assert provider.catalogs == [(FIRST.organization_id, DAY)]
    assert provider.requests == [
        (unit.organization_id, unit.uevcb_id, DAY) for unit in (FIRST, SECOND)
    ]
    assert first.proof_kind == "attested_edition"
    assert first.inputs.count() == 2
    assert first.snapshot is not None
    assert [unit["uevcb_eic"] for unit in first.snapshot.unit_series] == [
        FIRST.uevcb_eic,
        SECOND.uevcb_eic,
    ]
    assert first.snapshot.unit_series[0]["items"][0] == [START.isoformat(), "1.375000"]
    hours = official_schedule_hours(plant, START, END)
    assert len(hours) == 24
    assert {hour.planned_mwh for hour in hours} == {Decimal("4.125")}
    assert [(hour.interval_start, hour.interval_end) for hour in hours] == [
        (START + timedelta(hours=i), START + timedelta(hours=i + 1)) for i in range(24)
    ]
    assert official_schedule_hours(plant, START, END, known_by=NOW - timedelta(seconds=1)) == []

    provider.values[FIRST.uevcb_id] = Decimal("1.375000")
    provider.retrieved_at += timedelta(minutes=1)
    repeated = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert repeated is not None
    assert repeated.pk == first.pk
    provider.values[FIRST.uevcb_id] = Decimal("2")
    provider.revision = "corrected"
    corrected = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert corrected is not None
    assert corrected.pk != first.pk
    assert {hour.planned_mwh for hour in official_schedule_hours(plant, START, END)} == {
        Decimal("4.75")
    }
    assert official_schedule_hours(plant, START, END, known_by=NOW) == hours

    # A newer committed edition with a rolled-back / equal provider timestamp still wins by
    # knowledge sequence and does not collide with an earlier snapshot's retrieved_at.
    provider.retrieved_at = NOW
    provider.values[FIRST.uevcb_id] = Decimal("9")
    provider.revision = "clock-rollback"
    rollback_now = corrected.knowledge.available_at or (NOW + timedelta(minutes=2))
    monkeypatch.setattr(timezone, "now", lambda: rollback_now + timedelta(minutes=1))
    rolled_back = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert rolled_back is not None
    assert rolled_back.pk != corrected.pk
    assert rolled_back.retrieved_at == NOW
    assert {hour.planned_mwh for hour in official_schedule_hours(plant, START, END)} == {
        Decimal("11.75")
    }
    assert official_schedule_hours(plant, START, END, known_by=NOW) == hours
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    provider.retrieved_at = corrected.retrieved_at + timedelta(minutes=2)
    provider.values[FIRST.uevcb_id] = Decimal("1.375")
    provider.revision = "reverted"
    reverted = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert reverted is not None
    assert reverted.content_sha256 == first.content_sha256
    assert reverted.pk not in {first.pk, corrected.pk, rolled_back.pk}
    assert OfficialScheduleSnapshot.objects.count() == 4
    assert OfficialScheduleHour.objects.count() == 96
    assert [
        hour.interval_start
        for hour in official_schedule_hours(
            plant, START + timedelta(hours=4), START + timedelta(hours=5)
        )
    ] == [START + timedelta(hours=4)]

    for invalid in (None, "other", " ", "x" * 129):
        editions[842] = invalid
        provider.retrieved_at += timedelta(minutes=1)
        withheld = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
        assert withheld is not None
        assert withheld.outcome == "withheld"
        assert withheld.inputs.count() == 2
        assert official_schedule_hours(plant, START, END, known_by=provider.retrieved_at) == []
        assert official_schedule_hours(plant, START, END, known_by=NOW) == hours
    assert OfficialScheduleSnapshot.objects.count() == 4

    outside = Tenant.objects.create(name="Other")
    outside_region = Region.objects.create(
        tenant=outside, name="Other region", latitude=40, longitude=29, timezone="Europe/Istanbul"
    )
    other_plant = Plant.objects.create(region=outside_region, name="Other plant")
    assert official_schedule_hours(other_plant, START, END) == []


def test_missing_or_superseded_evidence_cannot_publish_an_incomplete_or_wrong_archive(
    site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    system, plant = site
    provider = ScheduleProvider()
    mapping = configure(site, provider, units=(FIRST, SECOND))
    with (
        permit_without_job_lease(system.admin, NOW) as publication,
        pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"),
    ):
        collect_official_schedule(mapping.pk, DAY, client=provider, publication=publication)
    assert OfficialScheduleSnapshot.objects.count() == 0
    provider.revision = "baseline"
    assert collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    provider.present = set()
    assert collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True) is None
    now += timedelta(hours=2)
    provider.present = {FIRST.uevcb_id}
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    provider.present = None
    now += timedelta(hours=2)
    provider.partial = SECOND.uevcb_id
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    provider.partial = None
    now += timedelta(hours=2)
    provider.response_unit = 999
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
        collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
        collect_official_schedule(
            mapping.pk, DAY, client=ScheduleProvider((SECOND, REPLACEMENT)), refresh=True
        )
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert OfficialScheduleHour.objects.count() == 24
    with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
        collect_official_schedule(
            mapping.pk, NOW.date() + timedelta(days=1), client=provider, refresh=True
        )
    provider.response_unit = None

    def revoke_while_fetching() -> None:
        provider.arrive = lambda: None
        assert revoke_official_schedule(mapping.pk, actor=system.admin)

    provider.arrive = revoke_while_fetching
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
        collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert not official_schedule_configured(plant)
    assert official_schedule_hours(plant, START, END) == []


def test_concurrent_reads_publish_the_same_snapshot_once(site: tuple[System, Plant]) -> None:
    mapping = configure(site, ScheduleProvider())
    with (
        permit_without_job_lease(site[0].admin, NOW) as publication,
        pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"),
    ):
        collect_official_schedule(
            mapping.pk, DAY, client=ScheduleProvider(), publication=publication
        )
    assert not OfficialScheduleSnapshot.objects.exists()
    fetched = Barrier(2)

    def deliver() -> int:
        close_old_connections()
        try:
            provider = ScheduleProvider()

            def wait_for_peer() -> None:
                fetched.wait(timeout=15)

            provider.arrive = wait_for_peer
            receipt = collect_official_schedule(mapping.pk, DAY, client=provider)
            assert receipt is not None
            snapshot = receipt.snapshot
            assert snapshot is not None
            return snapshot.pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        ids = list(workers.map(lambda _: deliver(), range(2)))
    assert ids[0] == ids[1]
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert OfficialScheduleHour.objects.count() == 24


def test_postgres_scope_constraints_and_erasure_preserve_unrelated_history(
    site: tuple[System, Plant],
) -> None:
    system, plant = site
    provider = ScheduleProvider()
    mapping = configure(site, provider)
    receipt = collect_official_schedule(mapping.pk, DAY, client=provider)
    assert receipt is not None
    snapshot = receipt.snapshot
    assert snapshot is not None
    with pytest.raises(IntegrityError, match="officialschedulemapping_plant_period_excl"):
        OfficialScheduleMapping.objects.create(plant=plant, starts_on=DAY)
    with pytest.raises(IntegrityError, match="officialscheduleunit_mapping_id_uniq"):
        OfficialScheduleUnit.objects.create(
            mapping=mapping,
            organization_id=40,
            uevcb_id=FIRST.uevcb_id,
            uevcb_eic=SECOND.uevcb_eic,
        )
    with pytest.raises(IntegrityError, match="officialschedulehour_interval_start_chk"):
        OfficialScheduleHour.objects.create(
            snapshot=snapshot, interval_start=START + timedelta(minutes=30), planned_mwh=1
        )
    with pytest.raises(IntegrityError, match="mapping identity is immutable"):
        OfficialScheduleMapping.objects.filter(pk=mapping.pk).update(measurement_basis=None)
    with pytest.raises(IntegrityError, match="snapshots are immutable"):
        OfficialScheduleSnapshot.objects.filter(pk=snapshot.pk).update(retrieved_at=NOW)

    Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW - timedelta(days=50))
    assert official_schedule_hours(plant, START, END) == []
    assert not official_schedule_configured(plant)
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
        collect_official_schedule(mapping.pk, DAY, client=provider)
    purge_expired(NOW)
    assert not OfficialScheduleMapping.objects.filter(pk=mapping.pk).exists()
    assert OfficialScheduleUnit.objects.count() == 0
    assert OfficialScheduleSnapshot.objects.count() == 0
    assert OfficialScheduleHour.objects.count() == 0


@pytest.mark.parametrize(
    "units",
    [
        (),
        (FIRST, FIRST),
        (FIRST, REPLACEMENT),
        (OfficialScheduleUnitInput(0, 841, FIRST.uevcb_eic),),
        (OfficialScheduleUnitInput(31, 841, "invalid"),),
    ],
)
def test_invalid_unit_selection_never_requests_an_aggregate(
    site: tuple[System, Plant],
    units: tuple[OfficialScheduleUnitInput, ...],
) -> None:
    provider = ScheduleProvider()
    with pytest.raises(EpiasError, match="invalid_epias_schedule_mapping"):
        configure(site, provider, units=units)
    assert provider.catalogs == []
    with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
        configure(site, provider, starts_on=DAY, ends_before=DAY)
    assert provider.catalogs == []
    assert OfficialScheduleMapping.objects.count() == 0


def test_read_requires_aware_delivery_and_retrieval_intervals(
    site: tuple[System, Plant],
) -> None:
    _, plant = site
    with pytest.raises(ValueError, match="timezone-aware interval"):
        official_schedule_hours(plant, START.replace(tzinfo=None), END)
    with pytest.raises(ValueError, match="nonempty interval"):
        official_schedule_hours(plant, END, START)
    with pytest.raises(ValueError, match="timezone-aware retrieval"):
        official_schedule_hours(plant, START, END, known_by=NOW.replace(tzinfo=None))


def test_different_operators_cannot_concurrently_assign_the_same_unit_in_one_workspace(
    site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = site
    sibling = sibling_plant(system)
    peer = User.objects.create(username="other-admin", is_staff=True, is_superuser=True)
    monkeypatch.setattr(market_admission, "PERSON_WAIT_SECONDS", 0.5)
    first_provider = ScheduleProvider((FIRST,))
    peer_provider = ScheduleProvider((FIRST, REPLACEMENT))

    def assign(
        target: Plant, actor: User, unit: OfficialScheduleUnitInput, provider: ScheduleProvider
    ) -> OfficialScheduleMapping:
        return configure_official_schedule(
            target.pk,
            actor=actor,
            starts_on=DAY,
            ends_before=None,
            units=(unit,),
            client=provider,
        )

    def reject_concurrent_verification() -> None:
        with pytest.raises(EpiasError) as denied:
            elsewhere(lambda: assign(sibling, peer, FIRST, peer_provider))
        assert str(denied.value) == "market_account_unavailable"
        assert peer_provider.catalogs == []
        assert peer_provider.requests == []

    def assign_to_sibling() -> str:
        with pytest.raises(EpiasError) as rejected:
            assign(sibling, peer, REPLACEMENT, peer_provider)
        return str(rejected.value)

    first_provider.catalog_arrive = reject_concurrent_verification
    with monkeypatch.context() as write_pause:
        original, failure = paused_in(
            write_pause,
            official_schedules,
            "_reject_shared_units",
            lambda: assign(plant, system.admin, FIRST, first_provider),
            assign_to_sibling,
            require_blocking=True,
        )

    assert first_provider.catalogs == [(FIRST.organization_id, DAY)]
    assert peer_provider.catalogs == [(REPLACEMENT.organization_id, DAY)]
    assert failure == "epias_schedule_unit_scope_overlap"
    assert OfficialScheduleMapping.objects.count() == 1

    other = Tenant.objects.create(name="Separate workspace")
    Region.objects.filter(pk=sibling.region_id).update(tenant=other)
    independent = configure((system, sibling), ScheduleProvider())
    assert independent.plant_id != original.plant_id
    for mapping in (original, independent):
        unit = mapping.units.get()
        assert collect_official_schedule(
            mapping.pk,
            DAY,
            client=ScheduleProvider(
                (OfficialScheduleUnitInput(unit.organization_id, unit.uevcb_id, unit.uevcb_eic),)
            ),
        )
    for mapping in (original, independent):
        seen = official_schedule_hours(mapping.plant, START, END)
        assert {hour.mapping_id for hour in seen} == {mapping.pk}


def test_reassignment_can_start_when_previous_scope_ends(site: tuple[System, Plant]) -> None:
    system, plant = site
    sibling = sibling_plant(system)
    provider = ScheduleProvider()
    first_end = DAY + timedelta(days=1)
    configure(site, provider, ends_before=first_end)
    alternate = (system, sibling)
    with pytest.raises(EpiasError, match="epias_schedule_unit_scope_overlap"):
        configure(alternate, provider, starts_on=DAY - timedelta(days=1), ends_before=first_end)
    earlier = configure(alternate, provider, starts_on=DAY - timedelta(days=1), ends_before=DAY)
    later = configure(alternate, provider, starts_on=first_end)
    assert (earlier.plant_id, later.plant_id) == (sibling.pk, sibling.pk)
    assert plant.pk != sibling.pk


def test_collection_refuses_a_future_delivery_day_before_making_a_request(
    site: tuple[System, Plant],
) -> None:
    mapping = configure(site, ScheduleProvider())
    provider = ScheduleProvider()
    tomorrow = NOW.date() + timedelta(days=1)
    with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
        collect_official_schedule(mapping.pk, tomorrow, client=provider)
    assert provider.catalogs == []
    assert provider.requests == []
    assert not OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date=tomorrow
    ).exists()


def test_absurd_unit_metadata_and_aggregate_energy_do_not_publish(
    site: tuple[System, Plant],
) -> None:
    provider = ScheduleProvider()
    provider.name = "a" * 301
    with pytest.raises(EpiasError, match="invalid_epias_schema"):
        configure(site, provider, starts_on=DAY - timedelta(days=1))
    assert OfficialScheduleMapping.objects.count() == 0
    provider.name = "Confirmed unit"
    mapping = configure(site, provider, units=(FIRST, SECOND))
    provider.revision = "unbounded"
    provider.values = {FIRST.uevcb_id: Decimal("500000000"), SECOND.uevcb_id: Decimal("500000000")}
    with pytest.raises(EpiasError, match="invalid_epias_energy"):
        collect_official_schedule(mapping.pk, DAY, client=provider)
    assert OfficialScheduleSnapshot.objects.count() == 0
    assert OfficialScheduleHour.objects.count() == 0


def test_direct_plan_validation_rejects_mismatched_identity_and_partial_hours(
    site: tuple[System, Plant],
) -> None:
    _, plant = site
    provider = ScheduleProvider()
    mapping = configure(site, provider)
    provider.response_unit = 999
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
        validated_plan_publication(
            read_official_schedule(mapping, DAY, provider, None), plant.current_configuration
        )
    provider.response_unit = None
    provider.partial = FIRST.uevcb_id
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        validated_plan_publication(
            read_official_schedule(mapping, DAY, provider, None), plant.current_configuration
        )


def test_two_unit_transfer_in_both_orders_is_withheld_without_common_proof(
    site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.models import EpiasJobStatus, OfficialScheduleJob
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job

    _, plant = site
    provider = ScheduleProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = configure(site, provider, units=(FIRST, SECOND))
    for offset, pair in enumerate(((3, 5), (1, 3))):
        day = DAY + timedelta(days=offset)
        provider.values = {841: Decimal(pair[0]), 842: Decimal(pair[1])}
        job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=day, available_at=NOW)
        assert run_official_schedule_job(job.pk, now=NOW)
        job.refresh_from_db()
        assert job.status == EpiasJobStatus.SUCCEEDED
        assert job.last_error == ""
        assert job.response_changed_at is None
        assert not OfficialScheduleSnapshot.objects.exists()
        assert not OfficialScheduleHour.objects.exists()
        assert official_schedule_hours(plant, START, END + timedelta(days=1)) == []
        receipt = mapping.receipts.get(target_date=day)
        assert (receipt.completeness, receipt.outcome, receipt.proof_kind) == (
            "complete",
            "withheld",
            "unproven",
        )
        assert all(
            "hours" not in item and item["page_count"] == 1 for item in receipt.unit_evidence
        )
        assert [
            Decimal(link.edition.payload[0][1])
            for link in receipt.inputs.select_related("edition").order_by("uevcb_eic")
        ] == list(pair)
        assert not run_official_schedule_job(job.pk, now=NOW)


def test_partial_sibling_failure_retains_validated_unit_and_preserves_valid_edition(
    site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.models import EpiasJobStatus, OfficialEdition, OfficialScheduleJob
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job
    from pyracast.metering.official_schedule_scheduler import request_official_schedule_recheck

    system, plant = site
    provider = ScheduleProvider()
    provider.revision = "first"
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    original = provider.first_kgup
    failure = ""

    def response(
        org: int, unit: int, day: date, *, deadline: float | None = None
    ) -> OfficialKgupDay:
        if unit == 842 and failure == "transport":
            raise EpiasError("epias_request_failed")
        answer = original(org, unit, day, deadline=deadline)
        return replace(
            answer,
            uevcb_id=999 if failure == "identity" and unit == 842 else unit,
        )

    monkeypatch.setattr(provider, "first_kgup", response)
    mapping = configure(site, provider, units=(FIRST, SECOND), starts_on=DAY - timedelta(days=5))
    failures = ("empty", "partial", "energy", "identity", "transport")
    baselines = {}
    for index, _ in enumerate(failures, 1):
        target = DAY - timedelta(days=5 - index)
        start = datetime.combine(target, datetime.min.time(), TIMEZONE).astimezone(UTC)
        end = start + timedelta(days=1)
        provider.values = {841: Decimal("1.375"), 842: Decimal("2.750")}
        provider.revision = f"base-{index}"
        assert collect_official_schedule(mapping.pk, target, client=provider)
        before = official_schedule_hours(plant, start, end)
        assert len(before) == 24
        baselines[target] = (start, end, before)
    for index, failure in enumerate(failures, 1):
        target = DAY - timedelta(days=5 - index)
        start, end, before = baselines[target]
        provider.retrieved_at += timedelta(minutes=1)
        provider.revision = f"rev-{index}"
        provider.values[841] = Decimal(index + 2)
        provider.present = {841} if failure == "empty" else None
        provider.partial = 842 if failure == "partial" else None
        provider.values[842] = Decimal("-1" if failure == "energy" else "2")
        assert request_official_schedule_recheck(
            system.admin, plant.pk, target, now=provider.retrieved_at
        )
        job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=target)
        assert not run_official_schedule_job(job.pk, now=provider.retrieved_at)
        job.refresh_from_db()
        assert job.status != EpiasJobStatus.SUCCEEDED
        assert not mapping.receipts.filter(outcome="partial").exists()
        assert not mapping.receipts.filter(completeness="incomplete").exists()
        sibling = (
            OfficialEdition.objects.filter(
                product="plan", target_date=target, uevcb_eic=FIRST.uevcb_eic
            )
            .order_by("-edition_number")
            .first()
        )
        assert sibling is not None
        assert sibling.provider_revision_token == f"rev-{index}"
        assert Decimal(sibling.payload[0][1]) == Decimal(index + 2)
        assert official_schedule_hours(plant, start, end) == before
    # Recovery on the last day reuses the committed sibling edition and fetches only unit 842.
    failure = ""
    provider.present = None
    provider.partial = None
    provider.values[842] = Decimal("2")
    provider.requests.clear()
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=DAY)
    assert job.status == EpiasJobStatus.PENDING
    provider.retrieved_at = job.available_at
    assert run_official_schedule_job(job.pk, now=provider.retrieved_at)
    assert provider.requests == [(SECOND.organization_id, SECOND.uevcb_id, DAY)]
    assert {hour.planned_mwh for hour in official_schedule_hours(plant, START, END)} == {
        Decimal("9")
    }


@pytest.mark.parametrize("previous_pages", [1, 2])
def test_a_superseded_edition_cannot_displace_a_later_complete_publication(
    site: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, previous_pages: int
) -> None:
    from pyracast.epias import kgup_items, publication_digest

    _, plant = site
    provider = ScheduleProvider()
    provider.revision = "original"
    mapping = configure(site, provider)
    original = provider.first_kgup
    page_count = previous_pages

    def response(
        org: int, unit: int, day: date, *, deadline: float | None = None
    ) -> OfficialKgupDay:
        answer = original(org, unit, day, deadline=deadline)
        size = 24 // page_count
        digests = tuple(
            publication_digest(kgup_items(answer.hours[i * size : (i + 1) * size]))
            for i in range(page_count)
        )
        return replace(answer, page_count=page_count, page_digests=digests)

    monkeypatch.setattr(provider, "first_kgup", response)
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    first = collect_official_schedule(mapping.pk, DAY, client=provider)
    assert first is not None
    assert first.outcome == "coherent"
    assert first.inputs.count() == 1
    before = official_schedule_hours(plant, START, END)
    assert len(before) == 24
    provider.revision = None
    page_count = 2
    provider.retrieved_at += timedelta(minutes=1)
    fresh = collect_official_schedule(mapping.pk, DAY, client=provider, refresh=True)
    assert fresh is not None
    assert fresh.outcome == "withheld"
    assert fresh.inputs.count() == 1
    assert fresh.inputs.get().edition.edition_number == 2
    assert official_schedule_hours(plant, START, END) == []
    first.knowledge.refresh_from_db()
    assert (
        official_schedule_hours(plant, START, END, known_by=first.knowledge.available_at) == before
    )


def test_second_collect_without_refresh_reuses_shared_editions_without_upstream_calls(
    site: tuple[System, Plant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import OfficialEdition

    _, plant = site
    provider = ScheduleProvider()
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    mapping = configure(site, provider)
    first = collect_official_schedule(mapping.pk, DAY, client=provider)
    assert first is not None
    assert first.outcome == "coherent"
    assert provider.requests == [(FIRST.organization_id, FIRST.uevcb_id, DAY)]

    second_transport = ScheduleProvider()
    second_transport.values[FIRST.uevcb_id] = Decimal("5.5")
    second_transport.retrieved_at = NOW + timedelta(minutes=1)
    provider.retrieved_at = second_transport.retrieved_at
    reused = collect_official_schedule(mapping.pk, DAY, client=second_transport)
    assert reused == first
    assert second_transport.catalogs == []
    assert second_transport.requests == []
    assert OfficialEdition.objects.filter(product="plan").count() == 1

    refreshed = collect_official_schedule(mapping.pk, DAY, client=second_transport, refresh=True)
    assert refreshed is not None
    assert refreshed.pk != first.pk
    assert second_transport.requests == [(FIRST.organization_id, FIRST.uevcb_id, DAY)]
    assert OfficialEdition.objects.filter(product="plan").count() == 2
    assert {hour.planned_mwh for hour in official_schedule_hours(plant, START, END)} == {
        Decimal("5.5")
    }
