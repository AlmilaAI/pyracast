from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from psycopg import sql

from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_models import OfficialScheduleMapping
from pyracast.plants.models import PlantConfiguration
from tests.support.domain import NOW
from tests.support.metering import connected
from tests.support.migrations import historical_rows, migrate, migrate_schema, table_columns
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling_plant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]


def stored_tables() -> dict[str, tuple[tuple[str, ...], list[str]]]:
    tables = {}
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names(cursor):
            cursor.execute(
                sql.SQL("SELECT to_jsonb(stored)::text FROM {} AS stored ORDER BY 1").format(
                    sql.Identifier(table)
                )
            )
            tables[table] = table_columns(table), [row for (row,) in cursor.fetchall()]
    return tables


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("duplicate", "Multiple active plants hold the same production meter EIC"),
        ("invalid_code", "cannot be verified"),
        ("zero_id", "cannot be verified"),
        ("declaration", "unsupported declared production meter EIC"),
        ("pending_submission", "unsupported declared production meter EIC"),
    ],
)
def test_refused_production_admission_preserves_every_table(
    monkeypatch: pytest.MonkeyPatch, case: str, refusal: str
) -> None:
    system, plant = make_plant(monkeypatch, eic="40W000000000841Y")
    sibling = sibling_plant(system)
    schema = migrate_schema(("metering", "0011_official_schedule_job_refused_call"))
    meters = historical_rows(schema, EpiasConnection)
    meters.create(
        plant_id=plant.pk,
        connected_by_id=system.admin.pk,
        enabled=case == "duplicate",
        provider_plant_id=0 if case == "zero_id" else 1,
        eic="invalid" if case == "invalid_code" else "40W000000000841Y",
    )
    if case == "duplicate":
        meters.create(
            plant_id=sibling.pk,
            connected_by_id=system.admin.pk,
            provider_plant_id=2,
            eic="40W000000000841Y",
        )
    if case == "declaration":
        assert sibling.current_configuration_id is not None
        historical_rows(schema, PlantConfiguration).filter(
            pk=sibling.current_configuration_id
        ).update(eic="invalid")
    if case == "pending_submission":
        schema.get_app_config("plants").get_model("PlantSubmission")._default_manager.create(
            plant_id=sibling.pk,
            base_configuration_id=sibling.current_configuration_id,
            submitted_by_id=system.member.pk,
            production_start=NOW.date(),
            mounting_type="fixed",
            eic="invalid",
        )
    before = stored_tables()
    with pytest.raises(RuntimeError, match=refusal):
        migrate(("metering", "0012_production_admission"))
    assert stored_tables() == before


@pytest.mark.parametrize(
    ("plan_state", "discovery_state", "protected_minutes"),
    [
        ("pending", "running", 4),
        ("published", "pending", 3),
        ("published", "running", 4),
        ("running", "published", 5),
        ("published", "published", 3),
        ("running", "running", 5),
    ],
)
def test_admission_upgrade_preserves_existing_pauses_and_outstanding_work(
    monkeypatch: pytest.MonkeyPatch, plan_state: str, discovery_state: str, protected_minutes: int
) -> None:
    _, plant, meter = connected(monkeypatch)
    schema = migrate_schema(("metering", "0011_official_schedule_job_refused_call"))
    mapping = historical_rows(schema, OfficialScheduleMapping).create(
        plant_id=plant.pk,
        starts_on=NOW.date(),
    )
    lease = uuid4()
    expiry = NOW + timedelta(minutes=4)
    pause = NOW + timedelta(minutes=30)
    multiple = plan_state != "pending" and discovery_state != "pending"
    discovery_pause = pause if multiple else pause - timedelta(minutes=10)
    plan_pause = pause - timedelta(minutes=1) if multiple else pause
    sent = NOW - timedelta(minutes=2)
    revision = historical_rows(schema, EpiasConnectionRevision).get(connection_id=meter.pk)
    discovery, _ = historical_rows(schema, ScheduleDiscoveryJob).update_or_create(
        connection_revision_id=revision.pk,
        defaults={
            "available_at": NOW,
            "provider_pause_until": discovery_pause,
            "status": "running" if discovery_state == "running" else "pending",
            "lease_token": lease if discovery_state == "running" else None,
            "lease_expires_at": expiry if discovery_state == "running" else None,
            "dispatched_at": sent - timedelta(minutes=1)
            if discovery_state == "published"
            else None,
        },
    )
    plan = historical_rows(schema, OfficialScheduleJob).create(
        mapping_id=mapping.pk,
        target_date=NOW.date(),
        available_at=NOW,
        provider_pause_until=plan_pause,
        last_call="plan",
        last_call_status="429",
        status="running" if plan_state == "running" else "pending",
        dispatched_at=sent if plan_state == "published" else None,
        lease_token=uuid4() if plan_state == "running" else None,
        lease_expires_at=expiry + timedelta(minutes=1) if plan_state == "running" else None,
    )

    migrate(("metering", "0012_production_admission"))
    account = MarketAccount.objects.get(pk=1)
    assert account.provider_pause_until == pause
    assert (account.last_call, account.last_call_status) == (
        ("", "") if multiple else ("plan", "429")
    )
    protected_until = NOW + timedelta(minutes=protected_minutes)
    if plan_state == "pending":
        assert (account.kind, account.work_id) == ("discover_first_kgup", discovery.pk)
        assert (account.lease_token, account.lease_expires_at) == (lease, protected_until)
        assert account.reserved_until is None
    else:
        assert (account.lease_token, account.lease_expires_at) == (None, None)
        assert account.reserved_until == protected_until
        if discovery_state == "pending":
            assert (account.kind, account.work_id) == ("collect_first_kgup", plan.pk)
        else:
            assert (account.kind, account.work_id) == ("cutover", None)
