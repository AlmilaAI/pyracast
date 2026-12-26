from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.db import read_snapshot
from pyracast.epias import EpiasCall, EpiasError, OfficialKgupDay, kgup_day_bounds
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import request_official_schedule_recheck
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    collect_official_schedule,
    configure_official_schedule,
    discover_official_schedule_mapping,
    official_schedule_configured,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.method_forecasts.as_issued_reads import as_issued_report
from pyracast.plants.models import MeasurementBasis, Plant
from tests.support.account_sessions import elsewhere
from tests.support.domain import NOW, System
from tests.support.meter_periods import meter_source
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider
from tests.support.official_schedule_jobs import setup as setup
from tests.support.plan_link import (
    FIRST_DAY,
    ORGANIZATION,
    OTHER_CODE,
    OTHER_UNIT,
    PLANT_CODE,
    RECONNECT_DAY,
    PlanLinkWorld,
    market_time,
)
from tests.support.plan_link import UNIT as ORIGINAL
from tests.support.plan_link import confirmed_world as confirmed_world
from tests.support.plan_link import connected_world as connected_world
from tests.support.plan_link import discovered_world as discovered_world
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)


def test_original_cutoff_preserves_plan_across_link_basis_code_and_catalogue_changes(
    discovered_world: PlanLinkWorld,
) -> None:
    world = discovered_world
    plant = world.plant
    automatic = OfficialScheduleMapping.objects.get(plant=plant)
    world.collect(FIRST_DAY)
    cutoff = world.clock.now
    bounds = kgup_day_bounds(FIRST_DAY)
    original = official_schedule_hours(plant, *bounds, known_by=cutoff)
    assert len(original) == 24
    assert original[12].planned_mwh == 10
    assert original[12].mapping_id == automatic.pk
    assert original[12].matches_meter
    assert original[12].measurement_basis is None

    def preserve() -> None:
        assert official_schedule_hours(plant, *bounds, known_by=cutoff) == original
        assert official_schedule_configured(plant, known_by=cutoff)
        state = automatic.states.get(knowledge__available_at__lte=cutoff)
        assert state.verified_units == [
            {"organization_id": ORGANIZATION, "uevcb_id": ORIGINAL[0], "uevcb_eic": ORIGINAL[1]}
        ]
        assert (
            automatic.receipts.get(snapshot_id=original[0].snapshot_id).unit_evidence[0]["uevcb_id"]
            == ORIGINAL[0]
        )

    def manual(start: date, end: date | None) -> OfficialScheduleMapping:
        return configure_official_schedule(
            plant.pk,
            actor=world.operator,
            starts_on=start,
            ends_before=end,
            units=(OfficialScheduleUnitInput(ORGANIZATION, *ORIGINAL),),
        )

    world.clock.at(cutoff + HOUR)
    first = manual(FIRST_DAY - timedelta(days=1), None)
    assert official_schedule_hours(plant, *bounds) == []
    preserve()
    assert collect_official_schedule(first.pk, FIRST_DAY)
    manual_cutoff = world.clock.now
    world.clock.at(cutoff + 2 * HOUR)
    second = manual(FIRST_DAY, RECONNECT_DAY)
    first.refresh_from_db()
    assert first.ends_before == FIRST_DAY
    assert official_schedule_hours(plant, *bounds, known_by=manual_cutoff)[0].mapping_id == first.pk
    preserve()
    assert collect_official_schedule(second.pk, FIRST_DAY)
    before_contradiction = world.clock.now
    world.clock.at(cutoff + 3 * HOUR)
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, *OTHER_UNIT))
    with pytest.raises(EpiasError, match="identity_mismatch"):
        collect_official_schedule(second.pk, FIRST_DAY, refresh=True)
    assert official_schedule_hours(plant, *bounds) == []
    assert (
        official_schedule_hours(plant, *bounds, known_by=before_contradiction)[0].mapping_id
        == second.pk
    )
    preserve()
    assert revoke_official_schedule(second.pk, actor=world.operator)
    assert official_schedule_hours(plant, *bounds) == original
    preserve()
    world.server.plant_units(PLANT_CODE, (503, 941, ORIGINAL[1]), pms_id=99)
    world.operator_reconnect()
    conn = world.connection()
    assert (
        discover_official_schedule_mapping(conn.pk, conn.revision, now=world.clock.now) == automatic
    )
    latest = automatic.states.latest("pk")
    assert latest.pms_plant_id == 99
    assert latest.verified_units[0]["uevcb_id"] == 941
    preserve()
    world.clock.at(world.clock.now + HOUR)
    world.confirm_basis(automatic)
    assert (
        official_schedule_hours(plant, *bounds)[0].measurement_basis == MeasurementBasis.NET_EXPORT
    )
    preserve()
    world.clock.at(world.clock.now + HOUR)
    world.save_code(OTHER_CODE)
    world.look_up()
    assert not official_schedule_hours(plant, *bounds)[0].matches_meter
    preserve()
    assert revoke_official_schedule(automatic.pk, actor=world.operator)
    assert official_schedule_hours(plant, *bounds) == []
    preserve()


def test_delayed_commit_rollback_and_interrupted_availability_preserve_cutoff_monotonicity(
    connected_world: PlanLinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering import official_schedule_knowledge as knowledge
    from pyracast.metering.jobs import run_epias_job
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import METER
    from pyracast.metering.models import EpiasCollectionJob, ScheduleKnowledge, ScheduleState

    world = connected_world
    conn = world.connection()
    plant = world.plant
    history = ScheduleKnowledge.objects.filter(plant=plant)
    assert history.earliest("sequence").comparison_eic == ""
    initial = history.count()
    t1 = world.clock.now
    while (work := reserve(t1, METER)) is not None:
        world.actors[METER](work[1])
    for meter_job_id in list(EpiasCollectionJob.objects.values_list("pk", flat=True)):
        run_epias_job(meter_job_id, now=t1)
    t2 = t1 + HOUR
    t3 = t2 + HOUR
    bounds = kgup_day_bounds(FIRST_DAY)

    def absent() -> None:
        assert not official_schedule_configured(plant, known_by=t2)
        assert official_schedule_hours(plant, *bounds, known_by=t2) == []

    with transaction.atomic():
        assert discover_official_schedule_mapping(conn.pk, conn.revision, now=t1)
        transaction.set_rollback(True)
    assert history.count() == initial
    assert not ScheduleState.objects.exists()
    with transaction.atomic():
        mapping = discover_official_schedule_mapping(conn.pk, conn.revision, now=t1)
        assert mapping is not None
        assert collect_official_schedule(mapping.pk, FIRST_DAY)
        world.confirm_basis(mapping)
        world.clock.at(t2)
        elsewhere(absent)
        world.clock.at(t3)
    absent()
    assert history.filter(available_at__gte=t3).count() == 3
    rows = official_schedule_hours(plant, *bounds, known_by=t3)
    assert len(rows) == 24
    assert rows[0].measurement_basis == MeasurementBasis.NET_EXPORT
    with monkeypatch.context() as patch:
        patch.setattr(
            knowledge, "publish_official_schedule_availability", lambda *args, **kwargs: None
        )
        world.clock.at(t3 + HOUR)
        world.disconnect()
        assert revoke_official_schedule(mapping.pk, actor=world.operator)
    assert history.filter(available_at=None).count() == 2
    assert official_schedule_hours(plant, *bounds) == []
    assert official_schedule_hours(plant, *bounds, known_by=t3 + HOUR) == rows
    world.clock.at(t3 + 2 * HOUR)
    knowledge.reconcile_official_schedule_availability()
    assert not history.filter(available_at=None).exists()
    stamps = [
        stamp
        for stamp in history.order_by("sequence").values_list("available_at", flat=True)
        if stamp is not None
    ]
    assert stamps == sorted(stamps)
    assert stamps[-2:] == [world.clock.now] * 2
    assert official_schedule_hours(plant, *bounds, known_by=t3 + HOUR) == rows
    assert official_schedule_hours(plant, *bounds, known_by=world.clock.now) == []


def test_comparison_workbook_and_as_issued_report_keep_plan_and_forecast_cutoffs(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    day = local_day(-1)
    cutoff = market_time(day - timedelta(days=1), 12)
    read.issue(-1, slot_at=cutoff, issued_at=cutoff, power_mw=9)
    read.issue(-1, slot_at=cutoff + HOUR, issued_at=cutoff + HOUR, power_mw=10)
    provider = JobProvider()
    provider.result = Decimal(2)
    mapping = configure_official_schedule(
        read.plant.pk,
        actor=read.system.admin,
        starts_on=day,
        ends_before=None,
        units=(UNIT,),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        client=provider,
    )
    assert collect_official_schedule(mapping.pk, day, client=provider)
    before = read.compare(-1, -1)
    assert before[0]["plan_state"] == "missing"
    assert any(h["planned_energy_mwh"] is not None for h in before[0]["hours"])
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    assert revoke_official_schedule(mapping.pk, actor=read.system.admin)
    assert read.compare(-1, -1)[0]["plan_state"] == "none"
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert read.compare(-1, -1) == before
    query = {
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
    }
    workbook = load_workbook(
        BytesIO(
            read.client.get(
                read.path("performance/export"), query, headers={"Accept-Language": "en"}
            ).content
        )
    )
    assert workbook.sheetnames == ["Days", "Hours", "About"]
    assert "KGÜP (MWh)" in [str(c.value or "") for c in workbook["Hours"][1]]
    workbook.close()
    source = meter_source(read.plant, read.system.member)
    configuration = read.plant.current_configuration
    assert configuration is not None
    acquisition((configuration, source), "settlement_injection", day=day, values=["8"] * 24)
    with read_snapshot():
        old = as_issued_report(read.plant, day, day, NOW).decisions["12:30"]
        current = as_issued_report(read.plant, day, day, NOW + HOUR).decisions["12:30"]
    assert current.forecast == old.forecast
    assert old.forecast.forecast is not None
    assert old.forecast.forecast.mae_mwh == 1
    assert old.kgup.hours == old.forecast.hours > 0
    assert current.kgup.hours == 0


def test_withheld_day_recheck_upgrade_and_newer_withheld_override(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, provider = setup
    provider.known_units = (UNIT, MOVED_UNIT)
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=provider.known_units,
        client=provider,
    )
    assert collect_official_schedule(mapping.pk, TODAY, client=provider)
    assert not OfficialScheduleSnapshot.objects.exists()
    original = provider.first_kgup

    def answer(org: int, unit: int, day: date, *, deadline: float | None = None) -> OfficialKgupDay:
        return replace(
            original(org, unit, day, deadline=deadline),
            provider_revision_token="checked" if provider.retrieved_at == NOW + 2 * HOUR else None,
        )

    monkeypatch.setattr(provider, "first_kgup", answer)
    monkeypatch.setattr(timezone, "now", lambda: provider.retrieved_at)
    bounds = kgup_day_bounds(TODAY)
    for i in range(1, 4):
        when = NOW + i * HOUR
        provider.retrieved_at = when
        assert request_official_schedule_recheck(system.admin, plant.pk, TODAY, now=when)
        job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
        assert run_official_schedule_job(job.pk, now=when)
        job.refresh_from_db()
        assert job.status == EpiasJobStatus.SUCCEEDED
        receipt = mapping.receipts.get(recheck_requested_at=when)
        assert receipt.unchanged == (i == 1)
        assert receipt.outcome == ("coherent" if i == 2 else "withheld")
    assert OfficialScheduleSnapshot.objects.count() == 1
    for i, n in enumerate((0, 0, 24, 0)):
        assert len(official_schedule_hours(plant, *bounds, known_by=NOW + i * HOUR)) == n


def test_published_evidence_is_immutable_and_hidden_while_availability_is_pending(
    confirmed_world: PlanLinkWorld,
) -> None:
    from django.db import IntegrityError

    from pyracast.metering.models import ScheduleKnowledge
    from pyracast.metering.official_schedule_knowledge import (
        publish_official_schedule_availability,
        reconcile_official_schedule_availability,
        record_knowledge,
    )

    world = confirmed_world
    link = world.only_link()
    receipt = link.receipts.get()
    bounds = kgup_day_bounds(FIRST_DAY)
    original = official_schedule_hours(world.plant, *bounds)
    assert len(original) == 24
    with pytest.raises(IntegrityError, match="immutable"):
        ScheduleKnowledge.objects.filter(pk=receipt.knowledge_id).update(available_at=NOW)
    with pytest.raises(IntegrityError):
        link.states.update(verified_units=[])
    with pytest.raises(IntegrityError):
        link.receipts.update(unit_evidence=[])
    with transaction.atomic():
        pending = record_knowledge(world.plant.pk)
        assert pending.available_at is None
        assert publish_official_schedule_availability(world.plant.pk) == 0
        assert reconcile_official_schedule_availability() == 0
        assert not official_schedule_hours(world.plant, *bounds)
        assert official_schedule_hours(world.plant, *bounds, known_by=world.clock.now) == original
    pending.refresh_from_db()
    assert pending.available_at == world.clock.now
    assert official_schedule_hours(world.plant, *bounds) == original
    assert publish_official_schedule_availability(world.plant.pk) == 0
    assert publish_official_schedule_availability(-1) == 0


@pytest.mark.parametrize("configured", [False, True])
def test_attestation_must_name_this_product_date_and_every_page(
    setup: tuple[System, Plant, JobProvider],
    configured: bool,
) -> None:
    from pyracast.epias import kgup_items, publication_digest
    from pyracast.metering.official_schedule_publication import (
        CoherentPlan,
        PlanPublication,
        WithheldPlan,
        validated_plan_publication,
    )
    from pyracast.metering.official_schedules import read_official_schedule

    system, plant, provider = setup
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=[UNIT],
        client=provider,
    )
    read = read_official_schedule(mapping, TODAY, provider, None)
    (day,) = read.days
    digests = tuple(
        publication_digest(kgup_items(hours)) for hours in (day.hours[:12], day.hours[12:])
    )
    edition = "edition"
    complete = replace(day, page_count=2, page_digests=digests, provider_revision_token=edition)

    def validate(*days: OfficialKgupDay) -> PlanPublication:
        return validated_plan_publication(
            replace(read, days=days), plant.current_configuration if configured else None
        )

    assert isinstance(validate(complete), CoherentPlan)
    for invalid in (None, "", " ", "x" * 129):
        assert isinstance(
            validate(replace(complete, provider_revision_token=invalid)), WithheldPlan
        )
    for malformed in (
        replace(complete, page_count=0, page_digests=()),
        replace(complete, page_count=2, page_digests=(digests[0],)),
        replace(complete, page_count=2, page_digests=("short", digests[1])),
        replace(complete, retrieved_at=NOW.replace(tzinfo=None)),
    ):
        with pytest.raises(EpiasError, match="invalid_epias_pagination"):
            validate(malformed)
    for missing in ((), (replace(complete, hours=()),)):
        with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
            validate(*missing)
    first_hour, *later_hours = complete.hours
    for refused, code in (
        (replace(complete, uevcb_id=complete.uevcb_id + 1), "epias_schedule_identity_mismatch"),
        (replace(complete, hours=()), "epias_official_schedule_partial"),
        (replace(complete, hours=tuple(later_hours)), "epias_official_schedule_partial"),
    ):
        with pytest.raises(EpiasError, match=code) as refusal:
            validate(refused)
        assert (refusal.value.call, refusal.value.received) == (EpiasCall.PLAN, True)
    bad_energy = replace(
        complete,
        hours=(replace(first_hour, planned_mwh=Decimal("-1")), *later_hours),
    )
    with pytest.raises(EpiasError, match="invalid_epias_energy"):
        validate(bad_energy)
    second_unit = replace(UNIT, uevcb_id=UNIT.uevcb_id + 1, uevcb_eic="40W000000000842Z")
    empty_second = replace(
        day, uevcb_id=second_unit.uevcb_id, hours=(), page_count=0, page_digests=()
    )
    with pytest.raises(EpiasError, match="epias_official_schedule_partial"):
        validated_plan_publication(
            replace(
                read,
                units=(UNIT, second_unit),
                dated_units=(UNIT, second_unit),
                days=(day, empty_second),
            ),
            None,
        )
    with pytest.raises(EpiasError, match="invalid_epias_schedule_mapping"):
        validated_plan_publication(replace(read, dated_units=()), None)
