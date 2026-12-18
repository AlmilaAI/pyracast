from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection

from pyracast.epias import kgup_day_bounds
from pyracast.errors import ConflictError
from pyracast.metering.market_controls import stop_official_resource
from pyracast.metering.models import (
    OfficialEdition,
    OfficialInput,
    OfficialResource,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialSubscription,
    ScheduleKnowledge,
    ScheduleReceipt,
    ScheduleState,
)
from pyracast.metering.official_schedule_knowledge import record_mapping_state
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
)
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from tests.support.domain import NOW
from tests.support.method_email import issue
from tests.support.method_issues import enroll
from tests.support.migrations import forward, migrate
from tests.support.notifications import freeze, prepare_without_wait, save_forecast_schedule
from tests.support.official_schedule import automatic_mapping
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)


def test_existing_single_unit_history_stays_private_during_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import transaction
    from django.db.models import Max

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=NOW - 10 * DAY)
    facts = PlantMethodFacts.objects.get(plant=plant)
    issue(facts, TODAY + DAY, NOW - HOUR, 10)
    schedule = save_forecast_schedule(system, ["operator@example.com"])
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=NOW,
        available_at=NOW,
        region_revision=system.region.revision,
        preparation_deadline=NOW + timedelta(minutes=15),
    )
    freeze(delivery, ["operator@example.com"])
    delivery.refresh_from_db()
    with transaction.atomic():
        prepare_without_wait(delivery, NOW)
    migrate(("metering", "0023_shared_market_directory"))
    closed = automatic_mapping(system, plant, TODAY - 376 * DAY, NOW, unit=UNIT)
    closed.ends_before = TODAY - DAY
    closed.save(update_fields=("ends_before",))
    current = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=TODAY - DAY,
        source=closed.source,
        connection_revision=closed.connection_revision,
        verified_revision=closed.verified_revision,
        pms_plant_id=closed.pms_plant_id,
        plant_eic=closed.plant_eic,
    )
    current.units.create(
        organization_id=UNIT.organization_id, uevcb_id=UNIT.uevcb_id, uevcb_eic=UNIT.uevcb_eic
    )
    history = OfficialScheduleSnapshot.objects.bulk_create(
        OfficialScheduleSnapshot(
            mapping=closed if n > 1 else current,
            target_date=TODAY - n * DAY,
            retrieved_at=NOW - n * DAY,
            content_sha256="a" * 64,
        )
        for n in range(1, 377)
    )
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot,
            interval_start=kgup_day_bounds(snapshot.target_date)[0] + h * HOUR,
            planned_mwh=Decimal(h),
        )
        for snapshot in history
        for h in range(24)
    )
    with transaction.atomic():
        next_seq = (
            ScheduleKnowledge.objects.filter(plant=plant).aggregate(last=Max("sequence"))["last"]
            or 0
        ) + 1
        known = ScheduleKnowledge.objects.create(
            plant=plant,
            sequence=next_seq,
            recorded_at=NOW,
            available_at=NOW,
            configuration=plant.current_configuration,
            enabled_connection_revision=closed.verified_revision,
            comparison_eic=closed.plant_eic,
            history_uncertain_before=NOW - 30 * DAY,
        )
        ScheduleState.objects.create(
            knowledge=known,
            mapping=closed,
            ends_before=closed.ends_before,
            verified_revision=closed.verified_revision,
            pms_plant_id=closed.pms_plant_id,
            verified_units=[
                {
                    "organization_id": UNIT.organization_id,
                    "uevcb_id": UNIT.uevcb_id,
                    "uevcb_eic": UNIT.uevcb_eic,
                }
            ],
            uncertain_before=NOW - 10 * DAY,
        )
        record_mapping_state(known, current)
        ScheduleReceipt.objects.bulk_create(
            ScheduleReceipt(
                knowledge=known,
                mapping=snapshot.mapping,
                target_date=snapshot.target_date,
                snapshot=snapshot,
                completeness="complete",
                outcome="coherent",
                proof_kind="single_response",
                retrieved_at=snapshot.retrieved_at,
                content_sha256=snapshot.content_sha256,
            )
            for snapshot in history
        )
        # Also seed a pre-migration withheld complete receipt without a snapshot.
        withheld_day = TODAY - 377 * DAY
        ScheduleReceipt.objects.create(
            knowledge=known,
            mapping=closed,
            target_date=withheld_day,
            snapshot=None,
            completeness="complete",
            outcome="withheld",
            proof_kind="unproven",
            retrieved_at=NOW - 377 * DAY,
            content_sha256="b" * 64,
        )
    revoked = OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=TODAY, revoked_at=NOW, revoked_by=system.admin
    )
    revoked.units.create(organization_id=31, uevcb_id=999, uevcb_eic=MOVED_UNIT.uevcb_eic)
    before = list(OfficialScheduleSnapshot.objects.order_by("pk").values())
    before_receipts = list(ScheduleReceipt.objects.order_by("pk").values())
    before_knowledge = list(ScheduleKnowledge.objects.order_by("pk").values())
    before_states = list(ScheduleState.objects.order_by("pk").values())
    before_issues = list(MethodIssue.objects.order_by("pk").values())
    before_deliveries = list(NotificationDelivery.objects.order_by("pk").values())
    before_hours = official_schedule_hours(plant, *kgup_day_bounds(TODAY - DAY), known_by=NOW)
    assert len(before_hours) == 24
    assert official_schedule_hours(plant, *kgup_day_bounds(withheld_day), known_by=NOW) == []
    forward()
    assert list(OfficialScheduleSnapshot.objects.order_by("pk").values()) == before
    assert list(ScheduleReceipt.objects.order_by("pk").values()) == before_receipts
    assert list(ScheduleKnowledge.objects.order_by("pk").values()) == before_knowledge
    assert list(ScheduleState.objects.order_by("pk").values()) == before_states
    assert list(MethodIssue.objects.order_by("pk").values()) == before_issues
    assert list(NotificationDelivery.objects.order_by("pk").values()) == before_deliveries
    assert (
        official_schedule_hours(plant, *kgup_day_bounds(TODAY - DAY), known_by=NOW) == before_hours
    )
    assert official_schedule_hours(plant, *kgup_day_bounds(withheld_day), known_by=NOW) == []
    assert OfficialScheduleHour.objects.count() == 9024
    assert OfficialResource.objects.get().uevcb_eic == UNIT.uevcb_eic
    assert set(OfficialSubscription.objects.values_list("mapping_id", flat=True)) == {
        closed.pk,
        current.pk,
    }
    assert not OfficialEdition.objects.exists()
    assert not OfficialInput.objects.exists()
    resource = OfficialResource.objects.get()
    with pytest.raises(ConflictError):
        stop_official_resource(resource.pk, actor=system.admin, expected_revision=1, reason="Check")
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    at = kgup_day_bounds(TODAY)[0] + timedelta(minutes=5)
    enqueue_official_schedule_jobs(at)
    job = OfficialScheduleJob.objects.get(mapping=current, target_date=TODAY)
    assert run_official_schedule_job(job.pk, now=at)
    assert provider.requests == [TODAY]
    assert OfficialInput.objects.get().receipt.mapping_id == current.pk


def test_a_suspended_manual_mapping_keeps_its_veto_and_unknown_history_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.regions.models import Region

    system, plant = make_plant(monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    migrate(("metering", "0023_shared_market_directory"))
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=TODAY - 30 * DAY,
        configured_by=system.admin,
        catalogue_contradicted_on=TODAY,
    )
    for unit in (UNIT, MOVED_UNIT):
        mapping.units.create(
            organization_id=unit.organization_id, uevcb_id=unit.uevcb_id, uevcb_eic=unit.uevcb_eic
        )
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=mapping,
        target_date=TODAY - DAY,
        retrieved_at=NOW,
        content_sha256="c" * 64,
    )
    forward()
    assert OfficialSubscription.objects.filter(mapping=mapping, active=True).count() == 2
    assert OfficialScheduleMapping.objects.get().catalogue_contradicted_on == TODAY
    assert OfficialScheduleSnapshot.objects.get().pk == snapshot.pk
    assert not OfficialEdition.objects.exists()
    assert not OfficialInput.objects.exists()
    for resource in OfficialResource.objects.all():
        with pytest.raises(ConflictError):
            stop_official_resource(
                resource.pk, actor=system.admin, expected_revision=1, reason="No"
            )


def test_enrollment_keeps_the_latest_identity_hint_when_an_earlier_mapping_sorts_later_and_reverses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    migrate(("metering", "0023_shared_market_directory"))
    later = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=TODAY - DAY,
        ends_before=None,
        configured_by=system.admin,
    )
    later.units.create(
        organization_id=UNIT.organization_id,
        uevcb_id=UNIT.uevcb_id,
        uevcb_eic=UNIT.uevcb_eic,
    )
    earlier = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=TODAY - 30 * DAY,
        ends_before=TODAY - DAY,
        configured_by=system.admin,
    )
    earlier.units.create(
        organization_id=29,
        uevcb_id=700,
        uevcb_eic=UNIT.uevcb_eic,
    )
    assert earlier.pk > later.pk

    forward()
    resource = OfficialResource.objects.get()
    assert resource.uevcb_eic == UNIT.uevcb_eic
    assert (resource.last_identity_date, resource.last_org_id, resource.last_uevcb_id) == (
        TODAY - DAY,
        UNIT.organization_id,
        UNIT.uevcb_id,
    )
    assert set(
        OfficialSubscription.objects.filter(resource=resource, active=True).values_list(
            "mapping_id", flat=True
        )
    ) == {later.pk, earlier.pk}

    migrate(("metering", "0023_shared_market_directory"))
    with connection.cursor() as cursor:
        tables = set(connection.introspection.table_names(cursor))
    assert "metering_officialresource" not in tables
    assert "metering_officialsubscription" not in tables
    assert set(OfficialScheduleMapping.objects.values_list("pk", flat=True)) == {
        later.pk,
        earlier.pk,
    }

    forward()
    reapplied = OfficialResource.objects.get()
    assert (reapplied.last_identity_date, reapplied.last_org_id, reapplied.last_uevcb_id) == (
        TODAY - DAY,
        UNIT.organization_id,
        UNIT.uevcb_id,
    )
    assert set(
        OfficialSubscription.objects.filter(resource=reapplied, active=True).values_list(
            "mapping_id", flat=True
        )
    ) == {later.pk, earlier.pk}
