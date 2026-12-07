from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from pyracast.epias import (
    SCHEDULE_ORG_BATCH,
    TIMEZONE,
    EpiasClient,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.metering.models import OfficialScheduleMapping, OfficialScheduleSnapshot
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    collect_official_schedule,
    configure_official_schedule,
    discover_official_schedule_mapping,
)
from tests.support.domain import NOW
from tests.support.metering import connected

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = NOW.astimezone(TIMEZONE).date()
PAST = TODAY - timedelta(days=7)
UNIT = EpiasScheduleUnit(841, "40W000000000841Z", "Verified solar unit")
OTHER_EIC = "40W000000000999Z"
OWNER = 30
PAST_OWNER = 10


class DatedCatalog(EpiasClient):
    def __init__(self) -> None:
        self.physical: dict[date, tuple[EpiasScheduleUnit, ...]] = {TODAY: (UNIT,), PAST: (UNIT,)}
        self.units: dict[date, dict[int, tuple[EpiasScheduleUnit, ...]]] = {
            TODAY: {OWNER: (UNIT,)},
            PAST: {OWNER: (UNIT,)},
        }
        self.one_org: list[tuple[date, int]] = []
        self.batch_reads: list[tuple[date, tuple[int, ...]]] = []
        self.roster_reads: list[date] = []
        self.plan_reads: list[tuple[date, int, int]] = []
        self.deadlines: list[float | None] = []

    def pms_plant_id(
        self, plant_eic: str, target_date: date, *, deadline: float | None = None
    ) -> int:
        self.deadlines.append(deadline)
        return 22 if target_date == TODAY else 17

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.deadlines.append(deadline)
        return self.physical[target_date]

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.one_org.append((target_date, organization_id))
        return self.units[target_date].get(organization_id, ())

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self.roster_reads.append(target_date)
        self.deadlines.append(deadline)
        return tuple(self.units[target_date])

    def bulk_schedule_units(
        self, organization_ids: tuple[int, ...], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        self.batch_reads.append((target_date, organization_ids))
        self.deadlines.append(deadline)
        return tuple(
            (organization_id, unit)
            for organization_id in organization_ids
            for unit in self.units[target_date][organization_id]
        )

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.deadlines.append(deadline)
        self.plan_reads.append((target_date, organization_id, uevcb_id))
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        return OfficialKgupDay(
            organization_id,
            uevcb_id,
            target_date,
            NOW,
            tuple(
                OfficialKgupHour(start + timedelta(hours=hour), Decimal("2.5"))
                for hour in range(24)
            ),
        )


def _bootstrap(monkeypatch: pytest.MonkeyPatch, provider: DatedCatalog) -> OfficialScheduleMapping:
    _, _, meter = connected(monkeypatch)
    mapping = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    assert mapping is not None
    return mapping


def test_automatic_history_uses_the_verified_owner_and_unit_id_for_the_delivery_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    transferred = EpiasScheduleUnit(191, UNIT.eic, "Historical solar unit")
    provider.physical[PAST] = (transferred,)
    provider.units[PAST] = {
        PAST_OWNER: (transferred,),
        OWNER: (EpiasScheduleUnit(999, OTHER_EIC, "Separate solar unit"),),
    }
    provider.deadlines.clear()

    snapshot = collect_official_schedule(mapping.pk, PAST, client=provider)

    assert snapshot is not None
    assert provider.plan_reads == [(PAST, PAST_OWNER, transferred.id)]
    assert provider.roster_reads == [TODAY, PAST]
    assert provider.one_org == []
    assert len(set(provider.deadlines)) == 1
    assert provider.deadlines[0] is not None
    assert (snapshot.unit_series[0]["organization_id"], snapshot.unit_series[0]["uevcb_id"]) == (
        PAST_OWNER,
        transferred.id,
    )
    assert snapshot.unit_series[0]["uevcb_eic"] == UNIT.eic
    assert snapshot.unit_series[0]["pms_plant_id"] == 17
    assert snapshot.officialschedulehour_set.filter(planned_mwh=Decimal("2.5")).count() == 24
    assert mapping.units.get().organization_id == OWNER


@pytest.mark.parametrize(
    "conflict",
    [
        EpiasScheduleUnit(442, UNIT.eic, "Conflicting numeric id"),
        EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"),
        EpiasScheduleUnit(UNIT.id, None, "Missing competing EIC"),
        UNIT,
    ],
)
def test_automatic_delivery_rejects_a_competing_catalog_identity_in_another_batch(
    monkeypatch: pytest.MonkeyPatch, conflict: EpiasScheduleUnit
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    unrelated: dict[int, tuple[EpiasScheduleUnit, ...]] = dict.fromkeys(
        range(1_000, 1_000 + SCHEDULE_ORG_BATCH - 1), ()
    )
    provider.units[PAST] = {OWNER: (UNIT,), **unrelated, PAST_OWNER: (conflict,)}

    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert [(day, len(ids)) for day, ids in provider.batch_reads] == [
        (TODAY, 1),
        (PAST, SCHEDULE_ORG_BATCH),
        (PAST, 1),
    ]
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_bootstrap_rejects_aliases_even_when_the_exact_pair_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    provider.units[TODAY] = {
        OWNER: (UNIT, EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"))
    }
    _, _, meter = connected(monkeypatch)

    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous"):
        discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)

    assert not OfficialScheduleMapping.objects.exists()
    assert provider.plan_reads == []


def test_manual_collection_keeps_its_explicit_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    system, plant, _ = connected(monkeypatch)
    assert UNIT.eic is not None
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(OfficialScheduleUnitInput(OWNER, UNIT.id, UNIT.eic),),
        client=provider,
    )
    provider.units[TODAY] = {OWNER: (UNIT,), PAST_OWNER: (UNIT,)}

    snapshot = collect_official_schedule(mapping.pk, TODAY, client=provider)

    assert snapshot is not None
    assert provider.plan_reads == [(TODAY, OWNER, UNIT.id)]
    assert provider.one_org == [(PAST, OWNER), (TODAY, OWNER)]
    assert provider.roster_reads == []


def test_manual_collection_rejects_a_conflicting_row_in_its_selected_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    system, plant, _ = connected(monkeypatch)
    assert UNIT.eic is not None
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(OfficialScheduleUnitInput(OWNER, UNIT.id, UNIT.eic),),
        client=provider,
    )
    provider.units[TODAY][OWNER] = (UNIT, EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"))

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        collect_official_schedule(mapping.pk, TODAY, client=provider)

    assert rejected.value.retryable is False
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_collection_requires_the_complete_physical_unit_set_before_owner_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    extra = EpiasScheduleUnit(999, OTHER_EIC, "New physical unit")
    provider.physical[PAST] = (UNIT, extra)

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert provider.roster_reads == [TODAY]
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_collection_wont_use_a_saved_owner_absent_from_the_dated_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    provider.units[PAST] = {PAST_OWNER: (EpiasScheduleUnit(999, OTHER_EIC, "Other unit"),)}

    with pytest.raises(EpiasError, match="epias_schedule_discovery_unmatched") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert provider.roster_reads == [TODAY, PAST]
    assert provider.one_org == []
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()
