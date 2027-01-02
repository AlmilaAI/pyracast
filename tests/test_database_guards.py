import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, Member
from pyracast.incidents.models import IncidentKind, IncidentRevision, OutageEffect, PlantIncident
from pyracast.incidents.operations import create_incident, save_incident
from pyracast.metering.models import EpiasConnection, LookupOutcome, PlantCodeProposal
from pyracast.metering.plant_codes import (
    _connect_proposal,
    connect_proposal,
    workspace_code_state,
)
from pyracast.method_forecasts.background_admission import COMPUTATIONS, Resource, free_places
from pyracast.method_forecasts.models import (
    RequestOrigin,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.operations import activate_configuration
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.disposable_database import disposable_database
from tests.support.domain import NOW
from tests.support.method_issues import capacity_of, enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

CODE_A = "40W0000000000014"
CODE_B = "40W000000000123R"


def _matched_proposal(plant: Plant, actor: Any, code: str, realtime_id: int) -> PlantCodeProposal:
    now = timezone.now()
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        proposed_by=actor,
        proposed_at=now,
        origin=ActingRole.WORKSPACE,
        available_at=now,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=realtime_id,
        settlement_plant_id=realtime_id + 100,
        epias_name=f"Plant {realtime_id}",
        offer_realtime_id=realtime_id,
        offer_settlement_id=realtime_id + 100,
        offer_registered_name=f"Plant {realtime_id}",
        looked_up_at=now,
    )
    connect_proposal(
        Member(actor),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        proposal.pk,
        workspace_code_state(plant).version,
    )
    proposal.refresh_from_db()
    return proposal


def _purge_region(region: Region, member: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    trash_region(Member(member), region.tenant_id, region.pk)
    expired_at = timezone.now() + RETENTION + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: expired_at)
    for _ in range(50):
        purge_expired(expired_at)
        if not Region.objects.filter(pk=region.pk).exists():
            break
    assert not Region.objects.filter(pk=region.pk).exists()


def _plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child)


def _find_postgres_container(docker: str, host: str, port: str) -> str:
    published = os.environ.get("PGPORT") or port
    by_port = subprocess.run(  # noqa: S603 -- fixed docker lookup for the test Postgres container.
        [docker, "ps", "--filter", f"publish={published}", "--format", "{{.Names}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.splitlines()
    if by_port:
        return by_port[0].strip()
    running = subprocess.run(  # noqa: S603 -- fixed docker lookup for the test Postgres container.
        [docker, "ps", "--format", "{{.Names}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.splitlines()
    for name in running:
        ips = subprocess.run(  # noqa: S603 -- fixed docker inspect on running local container.
            [
                docker,
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                name,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.split()
        if host in ips:
            return name
    raise AssertionError(f"No running Docker container found for PostgreSQL {host}:{port}.")


def _dump_and_restore(source_db: str, target_db: str) -> None:
    params = connections["default"].get_connection_params()
    host = str(params.get("host") or os.environ.get("PGHOST") or "127.0.0.1")
    port = str(params.get("port") or os.environ.get("PGPORT") or "5432")
    user = str(params.get("user") or os.environ.get("PGUSER") or "postgres")
    password = str(params.get("password") or os.environ.get("PGPASSWORD") or "")
    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    if pg_dump and pg_restore:
        env = {"PGPASSWORD": password} if password else {}
        dump = subprocess.run(  # noqa: S603 -- fixed local pg_dump invocation on test DB.
            [pg_dump, "-h", host, "-p", port, "-U", user, "-Fc", source_db],
            check=True,
            capture_output=True,
            env=env,
            timeout=120,
        )
        subprocess.run(  # noqa: S603 -- fixed local pg_restore invocation on disposable DB.
            [
                pg_restore,
                "-h",
                host,
                "-p",
                port,
                "-U",
                user,
                "-d",
                target_db,
                "--exit-on-error",
                "--single-transaction",
            ],
            input=dump.stdout,
            check=True,
            capture_output=True,
            env=env,
            timeout=120,
        )
        return
    docker = shutil.which("docker")
    assert docker is not None, "Neither pg_dump/pg_restore nor docker is available."
    container = _find_postgres_container(docker, host, port)
    env_flags = ["-e", f"PGPASSWORD={password}"] if password else []
    dump = subprocess.run(  # noqa: S603 -- fixed pg_dump inside the test Postgres container.
        [
            docker,
            "exec",
            *env_flags,
            container,
            "pg_dump",
            "-h",
            "127.0.0.1",
            "-U",
            user,
            "-Fc",
            source_db,
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    subprocess.run(  # noqa: S603 -- fixed pg_restore inside the test Postgres container.
        [
            docker,
            "exec",
            "-i",
            *env_flags,
            container,
            "pg_restore",
            "-h",
            "127.0.0.1",
            "-U",
            user,
            "-d",
            target_db,
            "--exit-on-error",
            "--single-transaction",
        ],
        input=dump.stdout,
        check=True,
        capture_output=True,
        timeout=120,
    )


def test_incident_revision_updates_are_refused_while_insert_and_purge_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    incident = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Trip",
        notes="",
        starts_at=NOW,
        ends_at=NOW + timedelta(hours=2),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    revision = IncidentRevision.objects.get(incident=incident, revision=1)

    forbidden_incident_updates: tuple[dict[str, Any], ...] = (
        {"snapshot": {}},
        {"actor": system.admin},
        {"created_at": NOW - timedelta(hours=1)},
        {"revision": 2},
    )
    for fields in forbidden_incident_updates:
        with (
            pytest.raises(IntegrityError, match="Recorded incident revisions are immutable"),
            transaction.atomic(),
        ):
            IncidentRevision.objects.filter(pk=revision.pk).update(**fields)

    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        kind=IncidentKind.INVERTER,
        title="Trip revised",
        notes="",
        starts_at=NOW,
        ends_at=NOW + timedelta(hours=3),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert IncidentRevision.objects.filter(incident=incident).count() == 2

    _purge_region(system.region, system.member, monkeypatch)
    assert not IncidentRevision.objects.filter(incident_id=incident.pk).exists()
    assert not PlantIncident.objects.filter(pk=incident.pk).exists()


def test_plant_configuration_allows_only_first_code_assignment_and_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    assert config.eic == ""
    assert config.code_run == 0

    forbidden_config_updates: tuple[dict[str, Any], ...] = (
        {"latitude": config.latitude + 0.5},
        {"longitude": config.longitude + 0.5},
        {"timezone": "UTC"},
        {"production_start": date(2025, 2, 1)},
        {"measurement_basis": MeasurementBasis.AC_GENERATION},
        {"region_revision": config.region_revision + 1},
        {"created_at": NOW - timedelta(days=1)},
        {"revision": 2},
        {"eic": CODE_A},
        {"eic": "", "code_run": 1},
        {"eic": "   ", "code_run": 1},
        {"eic": CODE_A, "code_run": 1, "latitude": config.latitude + 0.5},
    )
    for forbidden in forbidden_config_updates:
        with (
            pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
            transaction.atomic(),
        ):
            PlantConfiguration.objects.filter(pk=config.pk).update(**forbidden)

    # First plant-code assignment through the real plant_codes writer updates in place once.
    proposal = _matched_proposal(plant, system.member, CODE_A, realtime_id=71)
    with transaction.atomic():
        _connect_proposal(
            plant,
            None,
            proposal,
            ActedBy.system(),
            accepted_version=proposal.accepted_version,
        )
    plant.refresh_from_db()
    assert plant.current_configuration_id == config.pk
    config.refresh_from_db()
    assert config.eic == CODE_A
    assert config.code_run == 1

    # Any second update on that configuration is refused.
    for second_attempt in (
        {"eic": CODE_A, "code_run": 1},
        {"eic": CODE_A, "code_run": 2},
        {"eic": CODE_B, "code_run": 2},
    ):
        with (
            pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
            transaction.atomic(),
        ):
            PlantConfiguration.objects.filter(pk=config.pk).update(**second_attempt)

    # Connecting a different code inserts a new PlantConfiguration via activate_configuration.
    proposal_b = _matched_proposal(plant, system.member, CODE_B, realtime_id=72)
    connection_row = EpiasConnection.objects.get(plant=plant)
    with transaction.atomic():
        _connect_proposal(
            plant,
            connection_row,
            proposal_b,
            ActedBy.system(),
            accepted_version=proposal_b.accepted_version,
        )
    plant.refresh_from_db()
    assert plant.current_configuration_id != config.pk
    second_config = plant.current_configuration
    assert second_config is not None
    assert second_config.revision == 2
    assert second_config.eic == CODE_B
    assert second_config.code_run == 2

    # Pre-declared EIC with code_run=0 allows matching first assignment, refuses a different EIC.
    predeclared = activate_configuration(
        system.admin,
        plant,
        system.region,
        PlantParameters.of(plant.name, second_config),
        eic=CODE_A,
        code_run=0,
    )
    with (
        pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
        transaction.atomic(),
    ):
        PlantConfiguration.objects.filter(pk=predeclared.pk).update(eic=CODE_B, code_run=1)
    assert PlantConfiguration.objects.filter(pk=predeclared.pk).update(eic=CODE_A, code_run=1) == 1
    with (
        pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
        transaction.atomic(),
    ):
        PlantConfiguration.objects.filter(pk=predeclared.pk).update(eic=CODE_A, code_run=2)

    _purge_region(system.region, system.member, monkeypatch)
    assert not PlantConfiguration.objects.filter(plant_id=plant.pk).exists()
    assert not Plant.objects.filter(pk=plant.pk).exists()


def test_dispatcher_in_flight_query_uses_retrospective_dispatch_partial_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    capacity = capacity_of(plant)
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        facts=facts,
        capacity=capacity,
        actor=system.admin,
        origin=RequestOrigin.MANUAL,
        first_day=date(2025, 1, 1),
        last_day=date(2026, 12, 31),
        times=["09:00"],
        created_at=NOW,
    )
    base = datetime(2025, 1, 1, 6, 0, tzinfo=UTC)
    done_units = [
        RetrospectiveUnit(
            request=request,
            target_date=(base + timedelta(hours=i)).date(),
            slot_at=base + timedelta(hours=i),
            status=UnitStatus.DONE,
            outcome=UnitOutcome.COMPUTED,
            available_at=base + timedelta(hours=i),
            finished_at=base + timedelta(hours=i, minutes=5),
            dispatched_at=None,
        )
        for i in range(2500)
    ]
    done_units.append(
        RetrospectiveUnit(
            request=request,
            target_date=NOW.date(),
            slot_at=NOW,
            status=UnitStatus.PENDING,
            available_at=NOW,
            dispatched_at=NOW,
        )
    )
    RetrospectiveUnit.objects.bulk_create(done_units)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE method_forecasts_retrospectiveunit")

    with CaptureQueriesContext(connection) as queries:
        remaining = free_places(NOW, Resource.COMPUTATION)
    assert remaining < COMPUTATIONS

    statements = [q["sql"] for q in queries if "method_forecasts_retrospectiveunit" in q["sql"]]
    assert statements, "Expected free_places to query method_forecasts_retrospectiveunit."
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (FORMAT JSON) {statements[0]}")
        row = cursor.fetchone()
    assert row is not None
    raw_plan = row[0]
    plan_root = (json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan)[0]["Plan"]
    nodes = list(_plan_nodes(plan_root))
    indexes_used = {node.get("Index Name") for node in nodes if node.get("Index Name")}
    seq_scans = [
        node
        for node in nodes
        if node.get("Node Type") == "Seq Scan"
        and node.get("Relation Name") == "method_forecasts_retrospectiveunit"
    ]
    assert "retrospectiveunit_dispatch_idx" in indexes_used
    assert seq_scans == []


def test_restored_database_copy_retains_guards_and_dispatch_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    incident = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Before dump",
        notes="",
        starts_at=NOW,
        ends_at=NOW + timedelta(hours=1),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    revision = IncidentRevision.objects.get(incident=incident, revision=1)
    source_name = str(connections["default"].settings_dict["NAME"])

    with disposable_database("restored") as alias:
        target_name = str(connections[alias].settings_dict["NAME"])
        _dump_and_restore(source_name, target_name)
        restored = connections[alias]
        with restored.cursor() as cursor:
            with (
                pytest.raises(IntegrityError, match="Recorded incident revisions are immutable"),
                transaction.atomic(using=alias),
            ):
                cursor.execute(
                    "UPDATE incidents_incidentrevision SET snapshot = '{}'::jsonb WHERE id = %s",
                    [revision.pk],
                )
            with (
                pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
                transaction.atomic(using=alias),
            ):
                cursor.execute(
                    "UPDATE plants_plantconfiguration SET latitude = 41.0 WHERE id = %s",
                    [config.pk],
                )
            cursor.execute(
                "UPDATE plants_plantconfiguration SET eic = %s, code_run = 1 WHERE id = %s",
                [CODE_A, config.pk],
            )
            assert cursor.rowcount == 1
            with (
                pytest.raises(IntegrityError, match="Recorded plant configurations are immutable"),
                transaction.atomic(using=alias),
            ):
                cursor.execute(
                    "UPDATE plants_plantconfiguration SET eic = %s, code_run = 2 WHERE id = %s",
                    [CODE_B, config.pk],
                )
            cursor.execute(
                """
                SELECT i.indisvalid
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema() AND c.relname = 'retrospectiveunit_dispatch_idx'
                """
            )
            assert cursor.fetchone() == (True,)
