from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import httpx
import psycopg.errors
import pytest
from django.conf import LazySettings
from django.db import IntegrityError, connection, migrations, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.writer import MigrationWriter
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.db import RenameModelWithGeneratedNames
from pyracast.forecasts.models import DispatcherStatus
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.rows import RowValues, row_sha256, row_values
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    OfficialScheduleJob,
)
from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.hosted_weather import FIXED_DAY, POINT, RUN, recorded_history
from tests.support.migrations import (
    checks,
    forward,
    historical_create,
    historical_rows,
    migrate,
    migrate_schema,
    table_columns,
)
from tests.support.migrations import row_values as saved_values
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup
from tests.support.openmeteo import clock
from tests.support.weather_loads import AS_OF, HOUR, WeatherKey, WeatherScenario, midnight
from tests.support.weather_loads import weather as weather

PREVIOUS = ("hosted_weather", "0001_initial")
BEFORE_ACCOUNT = ("metering", "0011_official_schedule_job_refused_call")
WITH_ACCOUNT = ("metering", "0012_production_admission")
BEFORE_SYSTEM_METERING = ("plants", "0021_outage_history_rechecked_event")
WITH_SYSTEM_METERING = ("plants", "0022_system_metering")
BACKGROUND_PREDECESSORS = (
    ("hosted_weather", "0002_hostedrun_version"),
    ("forecasts", "0011_outage_dispatch_phase"),
)
BEFORE_BACKGROUND = (*BACKGROUND_PREDECESSORS, WITH_ACCOUNT, WITH_SYSTEM_METERING)
BEFORE_RECHECKS = ("hosted_weather", "0003_weather_history")
WITH_RECHECKS = ("hosted_weather", "0004_weather_history_rechecks")


@pytest.mark.django_db(transaction=True)
def test_existing_weather_rows_keep_their_data_and_become_version_one() -> None:
    window = HourWindow(RUN, RUN + 3 * DAY)
    model = Model.ICON_GLOBAL
    series = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        RUN,
        window,
        now=clock,
        transport=httpx.MockTransport(recorded_history),
    )
    values = row_values(HistoryItem(model, "single_run", RUN, window), series)
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        runs = apps.get_model("hosted_weather", "HostedRun")._default_manager
        original = runs.create(**values, sha256=row_sha256(values))
        before = saved_values(runs.filter(pk=original.pk))
    finally:
        forward()

    after = saved_values(HostedRun.objects.filter(pk=original.pk))
    assert after.pop("version") == 1
    assert after == before
    assert "hostedrun_version_chk" in checks("hosted_weather_hostedrun")


def previous_weather() -> tuple[dict[str, Any], ...]:
    access = access_for("", production=False)
    model = Model.ICON_GLOBAL
    named_window = HourWindow(RUN, RUN + 3 * DAY)
    fixed_window = HourWindow(FIXED_DAY, FIXED_DAY + DAY)
    transport = httpx.MockTransport(recorded_history)
    named = row_values(
        HistoryItem(model, "single_run", RUN, named_window),
        fetch_run(access, model, POINT, RUN, named_window, now=clock, transport=transport),
    )
    fixed = row_values(
        HistoryItem(model, "fixed_48h", None, fixed_window),
        fetch_by_lead(access, model, POINT, fixed_window, 2, now=clock, transport=transport),
    )
    newer: RowValues = {**named, "fetched_at": named["fetched_at"] + timedelta(hours=1)}
    return (
        {**fixed, "version": 1, "sha256": row_sha256(fixed)},
        {**named, "version": 1, "sha256": row_sha256(named)},
        {**newer, "version": 2, "sha256": row_sha256(newer)},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("plant_start", "account_released"),
    [(BEFORE_SYSTEM_METERING, False), (WITH_SYSTEM_METERING, False), (WITH_SYSTEM_METERING, True)],
    ids=["main", "system-metering-first", "account-first"],
)
def test_background_upgrade_preserves_acquisitions_and_running_system_state(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    plant_start: tuple[str, str],
    account_released: bool,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant, _provider = setup
    mapping = manual_mapping(system, plant)
    weather = previous_weather()
    try:
        before_account = (*BACKGROUND_PREDECESSORS, BEFORE_ACCOUNT, plant_start)
        start = BEFORE_BACKGROUND if account_released else before_account
        old = migrate_schema(*before_account)
        if account_released:
            old = migrate_schema(*start)
            accounts = historical_rows(old, MarketAccount)
            assert accounts.values_list("pk", flat=True).get() == 1
            accounts.update(
                provider_pause_until=NOW + DAY, last_call="plan", last_call_status="429"
            )
            expected_account = accounts.values().get()
        runs = historical_rows(old, HostedRun)
        for values in weather:
            runs.create(**values)
        old_weather = list(runs.order_by("pk").values())

        record_dispatch_phase("retrospective", NOW - timedelta(minutes=1), published=1)
        record_dispatch_phase("retrospective", NOW, "items_failed:2", duration_ms=21, published=3)
        record_dispatch_phase("outage_detection", NOW, published=2)
        heartbeat = historical_rows(old, DispatcherStatus)
        old_heartbeat = heartbeat.values().get(pk="retrospective")
        outage_heartbeat = heartbeat.values().get(pk="outage_detection")

        meter = historical_create(
            old,
            EpiasConnection,
            plant_id=plant.pk,
            provider_plant_id=7,
            eic="40X0000000000001",
            name="Solar plant",
            connected_by_id=system.admin.pk,
        )
        historical_create(
            old,
            EpiasConnectionRevision,
            connection_id=meter.pk,
            revision=1,
            provider_plant_id=7,
            eic=meter.eic,
            connected_at=NOW,
        )
        jobs = historical_rows(old, EpiasCollectionJob)
        job_values = {
            "connection_id": meter.pk,
            "plant_id": plant.pk,
            "configuration_id": plant.current_configuration_id,
            "connection_revision": 1,
            "provider_plant": {"id": 7, "eic": meter.eic},
            "scheduled_for": NOW,
            "available_at": NOW,
        }
        initial = jobs.create(target_date=NOW.date() - 2 * DAY, **job_values)
        nightly = jobs.create(
            target_date=NOW.date() - DAY,
            retry_until=NOW + timedelta(hours=1),
            **job_values,
            **(
                {"last_call": "realtime_generation", "last_call_status": "429"}
                if account_released
                else {}
            ),
        )
        leased = jobs.create(
            target_date=NOW.date() - 3 * DAY,
            status="running",
            attempts=1,
            lease_token=uuid4(),
            lease_expires_at=NOW + LEASE,
            **job_values,
        )
        old_jobs = list(jobs.order_by("pk").values())
        market = historical_create(
            old,
            OfficialScheduleJob,
            mapping_id=mapping.pk,
            target_date=NOW.date() - DAY,
            available_at=NOW + timedelta(hours=6),
            provider_pause_until=NOW + timedelta(hours=4),
            retry_until=NOW + timedelta(hours=9),
            attempts=2,
            automatic_returns=2,
            last_error="epias_provider_failure",
            last_call="plan",
            last_call_status="429",
        )
        migrated_market = {
            **historical_rows(old, OfficialScheduleJob).values().get(pk=market.pk),
            "response_changed_at": None,
            "capacity_refused_at": None,
            "capacity_refused_configuration_id": None,
            "capacity_refused_capacity_id": None,
            "repair_requested": False,
        }

        if not account_released:
            expected_account = {
                "id": 1,
                "kind": "",
                "work_id": None,
                "lease_token": None,
                "lease_expires_at": None,
                "reserved_until": None,
                "provider_pause_until": market.provider_pause_until,
                "last_call": "plan",
                "last_call_status": "429",
            }
        forward()
        assert MarketAccount.objects.values().get() == expected_account
        assert list(HostedRun.objects.order_by("pk").values()) == old_weather
        assert OfficialScheduleJob.objects.values().get(pk=market.pk) == migrated_market
        assert DispatcherStatus.objects.values().get(pk="outage_detection") == outage_heartbeat

        new_heartbeat = {**old_heartbeat, "phase": "background"}
        migrated_heartbeat = DispatcherStatus.objects.filter(pk="background").values().first()
        rejected_phases: dict[str, str | None] = {}
        for phase in ("reconcile", "background"):
            try:
                with transaction.atomic():
                    record_dispatch_phase(phase, NOW, "items_failed:2", duration_ms=21, published=3)
            except IntegrityError as error:
                cause = error.__cause__
                if not isinstance(cause, psycopg.errors.CheckViolation):
                    raise
                if cause.diag.constraint_name != "dispatcherstatus_phase_chk":
                    raise
                rejected_phases[phase] = cause.diag.constraint_name
        assert rejected_phases == {}
        assert migrated_heartbeat == new_heartbeat
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert not DispatcherStatus.objects.filter(pk="retrospective").exists()
        assert DispatcherStatus.objects.get(pk="reconcile").succeeded_at is None

        assert {"background", "dispatched_at"} <= set(table_columns("metering_epiascollectionjob"))
        classifications = {initial.pk: True, nightly.pk: False, leased.pk: True}
        expected_jobs = [
            {
                "last_call": "",
                "last_call_status": "",
                **job,
                "status": "superseded",
                "lease_token": None,
                "lease_expires_at": None,
                "background": classifications[job["id"]],
                "dispatched_at": None,
                "attempt_ended_at": None,
                "requirement_id": None,
                "receipt_id": None,
                "subscription_id": None,
                "active_meter_request_id": None,
            }
            for job in old_jobs
        ]
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == expected_jobs

        forward()
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == expected_jobs

        old = migrate_schema(*start)
        legacy_heartbeat = historical_rows(old, DispatcherStatus)
        assert legacy_heartbeat.values().get(pk="retrospective") == old_heartbeat
        assert not legacy_heartbeat.filter(pk__in=("reconcile", "background")).exists()
        forward()
        assert DispatcherStatus.objects.values().get(pk="background") == new_heartbeat
        assert MarketAccount.objects.values().get() == expected_account
        assert not DispatcherStatus.objects.filter(pk="reconcile").exists()
        assert list(HostedRun.objects.order_by("pk").values()) == old_weather
        replayed_jobs = [{**job, "background": False} for job in expected_jobs]
        assert list(EpiasCollectionJob.objects.order_by("pk").values()) == replayed_jobs
        assert OfficialScheduleJob.objects.values().get(pk=market.pk) == migrated_market
    finally:
        forward()


@pytest.mark.django_db(transaction=True)
def test_history_upgrade_seeds_limits_and_enforces_open_load_and_month_uniqueness(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    _system, plant, _provider = setup
    try:
        migrate(*BEFORE_BACKGROUND)
        current = migrate_schema(
            ("hosted_weather", "0006_weather_acquisition_coordination"),
            ("forecasts", "0012_preparation_and_background"),
            ("plants", "0034_production_import_job"),
        )
        with connection.cursor() as cursor:
            tables = set(connection.introspection.table_names(cursor))
        assert {
            "hosted_weather_weatherhistoryload",
            "hosted_weather_weatherhistoryhold",
            "hosted_weather_weatherhistoryallowance",
            "hosted_weather_weatherhistorysettings",
            "hosted_weather_hostedrunrecheck",
        } <= tables
        settings = current.get_registered_model(
            "hosted_weather", "WeatherHistorySettings"
        )._default_manager
        holds = current.get_registered_model(
            "hosted_weather", "WeatherHistoryHold"
        )._default_manager
        allowances = current.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager
        loads = current.get_registered_model(
            "hosted_weather", "WeatherHistoryLoad"
        )._default_manager
        assert settings.values_list("calls_per_load", "calls_per_month").get() == (2500, 10000)
        assert holds.values_list("until", "access_refused").get() == (None, False)
        assert not allowances.exists()
        assert not loads.exists()
        assert (
            Plant.objects.values_list("last_background_served_at", flat=True).get(pk=plant.pk)
            is None
        )

        month = date(2026, 11, 1)
        allowance = allowances.create(month=month)
        assert allowances.values_list("calls", flat=True).get(pk=allowance.pk) == 0
        with pytest.raises(IntegrityError) as duplicate_month, transaction.atomic():
            allowances.create(month=month)
        assert isinstance(duplicate_month.value.__cause__, psycopg.errors.UniqueViolation)
        second = allowances.create(month=date(2026, 12, 1))
        assert allowances.values_list("calls", flat=True).get(pk=second.pk) == 0

        load_values = {
            "plant_id": plant.pk,
            "region_revision": plant.region.revision,
            "latitude": plant.region.latitude,
            "longitude": plant.region.longitude,
            "mode": "paid",
            "first_day": NOW.date() - DAY,
            "until": NOW,
            "created_at": NOW,
            "planned": 1,
        }
        load: Any = loads.create(**load_values)
        assert (load.status, load.calls, load.failures, load.attempts) == ("queued", 0, 0, 0)
        assert (load.dispatched_at, load.lease_token, load.lease_expires_at) == (None, None, None)
        with pytest.raises(IntegrityError) as duplicate_load, transaction.atomic():
            loads.create(**load_values)
        assert isinstance(duplicate_load.value.__cause__, psycopg.errors.UniqueViolation)

        loads.filter(pk=load.pk).update(status="finished", finished_at=NOW)
        assert loads.create(**load_values).pk != load.pk
    finally:
        forward()


@pytest.mark.django_db(transaction=True)
def test_weather_history_upgrade_keeps_timed_evidence_without_counting_historic_responses(
    weather: WeatherScenario,
) -> None:
    first = date(2026, 4, 1)
    primary = weather.plant("Historic stopped plant", first=first)
    neighbor = weather.plant("Other plant at the same point", first=first)
    historic_empty = weather.plant("Historic empty response", longitude=35.2, first=first)
    for plant in (primary, neighbor, historic_empty):
        weather.connect(plant)

    fixed = WeatherKey(Model.ICON_GLOBAL, midnight(first), "fixed_24h")
    fixed_with_existing_deadline = WeatherKey(Model.GFS_GLOBAL, midnight(first), "fixed_24h")
    fixed_key = f"{fixed.model}/{fixed.kind}/{fixed.first_hour.isoformat()}"
    later_key = (
        f"{fixed_with_existing_deadline.model}/{fixed_with_existing_deadline.kind}/"
        f"{fixed_with_existing_deadline.first_hour.isoformat()}"
    )
    created = AS_OF - 2 * DAY
    other_markers = {
        "deferred_until": (AS_OF - DAY).isoformat(),
        "recovered_at": created.isoformat(),
    }
    existing_deadline = AS_OF + 29 * DAY
    named_hours = [midnight(date(2026, 6, 11) + i * DAY) for i in range(20)]
    month = AS_OF.date().replace(day=1)

    try:
        old = migrate_schema(BEFORE_RECHECKS)
        loads = old.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        old_receipts = old.get_registered_model(
            "hosted_weather", "HostedRunAbsence"
        )._default_manager
        allowance = old.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager
        for index, hour in enumerate(named_hours):
            old_receipts.create(
                latitude=primary.region.latitude,
                longitude=primary.region.longitude,
                mode="paid",
                model=Model.ECMWF_IFS025,
                kind="single_run",
                first_hour=hour,
                recorded_at=AS_OF - (30 * DAY if index == 0 else HOUR),
            )
        for plant, reason in (
            (primary, "request_refused"),
            (neighbor, "unreadable_response"),
            (historic_empty, "provider_run_empty"),
        ):
            loads.create(
                plant_id=plant.pk,
                region_revision=plant.region.revision,
                latitude=plant.region.latitude,
                longitude=plant.region.longitude,
                mode="paid",
                first_day=first,
                until=created.replace(minute=0, second=0),
                production_days=[first],
                planned=2,
                status="stopped",
                stop_reason=reason,
                created_at=created,
                calls=12,
                attempts=6,
                failures=6,
                set_aside={
                    fixed_key: {"refused": True, **other_markers},
                    later_key: {"refused": True, "recheck_at": existing_deadline.isoformat()},
                }
                if plant == primary
                else {fixed_key: other_markers},
            )
        allowance.create(month=month, calls=42)
        receipts_before = list(old_receipts.order_by("pk").values())
        loads_before = list(loads.order_by("pk").values())
        allowance_before = list(allowance.values())
        latest = migrate_schema(WITH_RECHECKS)
        receipts = latest.get_model("hosted_weather", "HostedRunRecheck")._default_manager
        loads = latest.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager
        allowance = latest.get_registered_model(
            "hosted_weather", "WeatherHistoryAllowance"
        )._default_manager
        assert list(receipts.order_by("pk").values()) == receipts_before
        assert list(allowance.values()) == allowance_before
        loads_before[0]["set_aside"] = {
            fixed_key: {**other_markers, "recheck_at": (created + 30 * DAY).isoformat()},
            later_key: {"recheck_at": existing_deadline.isoformat()},
        }
        assert list(loads.order_by("pk").values()) == [
            {**load, "no_data_count": 0, "next_trial_at": None} for load in loads_before
        ]
        assert not HostedRun.objects.exists()
        assert weather.requests == []
        forward()

        def buyable(plant: Plant) -> set[WeatherKey]:
            return {
                WeatherKey(item.model, item.window.start, item.kind)
                for item in quote_weather_history(plant, AS_OF).keys
            }

        ambiguous = {WeatherKey(Model.ECMWF_IFS025, hour) for hour in named_hours} | {
            fixed,
            fixed_with_existing_deadline,
        }
        assert ambiguous <= buyable(primary)
        assert ambiguous <= buyable(neighbor)
        assert quote_weather_history(primary, AS_OF).deferred_until is None
        assert "Stopped: The weather service returned no data" in weather.page(historic_empty)
        assert "Durdu: Hava servisi veri döndürmedi" in weather.page(historic_empty, "tr")
        assert "Manage in settings" in weather.page(historic_empty)
        assert "retry_weather_feed" in weather.client.get("/admin/settings/").content.decode()
    finally:
        forward()


def receipt_names(table: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass "
            "UNION ALL SELECT relname FROM pg_class "
            "WHERE oid = pg_get_serial_sequence(%s, 'id')::regclass",
            [table, table],
        )
        return {name for (name,) in cursor.fetchall()}


def expected_receipt_names(model: str) -> set[str]:
    columns = ("id", "latitude", "longitude", "mode", "model", "kind", "first_hour", "recorded_at")
    generated = ("pkey", "id_seq", *(f"{column}_not_null" for column in columns))
    declared = ("key_uniq", "kind_chk", "mode_chk", "model_chk", "point_chk")
    return {f"hosted_weather_{model}_{suffix}" for suffix in generated} | {
        f"{model}_{suffix}" for suffix in declared
    }


@pytest.mark.django_db(transaction=True)
def test_weather_receipt_rename_carries_the_generated_names_and_reverses_them() -> None:
    try:
        migrate(BEFORE_RECHECKS)
        assert receipt_names("hosted_weather_hostedrunabsence") == expected_receipt_names(
            "hostedrunabsence"
        )
        migrate(WITH_RECHECKS)
        assert receipt_names("hosted_weather_hostedrunrecheck") == expected_receipt_names(
            "hostedrunrecheck"
        )
        migrate(("hosted_weather", "0005_hosted_weather_contracts_and_availability"))
        assert receipt_names("hosted_weather_hostedrunrecheck") == expected_receipt_names(
            "hostedrunrecheck"
        ) | {
            "hosted_weather_hostedrunrecheck_contract_sha256_not_null",
            "hostedrunrecheck_contract_sha256_chk",
        }
        forward()
        assert receipt_names("hosted_weather_hostedrunrecheck") == (
            expected_receipt_names("hostedrunrecheck")
            - {"hosted_weather_hostedrunrecheck_recorded_at_not_null"}
        ) | {
            "hosted_weather_hostedrunrech_last_validated_generation_not_null",
            "hosted_weather_hostedrunrecheck_cause_not_null",
            "hosted_weather_hostedrunrecheck_contract_sha256_not_null",
            "hosted_weather_hostedrunrecheck_last_attempted_version_check",
            "hosted_weather_hostedrunrecheck_last_validated_generation_check",
            "hosted_weather_hostedrunrecheck_last_validated_outcome_not_null",
            "hosted_weather_hostedrunrecheck_next_generation_check",
            "hosted_weather_hostedrunrecheck_next_generation_not_null",
            "hostedrunrecheck_cause_chk",
            "hostedrunrecheck_claim_chk",
            "hostedrunrecheck_contract_sha256_chk",
            "hostedrunrecheck_cycle_chk",
            "hostedrunrecheck_due_chk",
            "hostedrunrecheck_generation_chk",
            "hostedrunrecheck_last_validated_outcome_chk",
        }
    finally:
        forward()


def test_weather_receipt_rename_survives_the_migration_writer_with_its_generated_names() -> None:
    rename = next(
        operation
        for operation in MigrationLoader(None).get_migration(*WITH_RECHECKS).operations
        if isinstance(operation, RenameModelWithGeneratedNames)
    )
    name, args, kwargs = rename.deconstruct()
    rebuilt = RenameModelWithGeneratedNames(*args, **kwargs)

    source, imports = MigrationWriter.serialize(rename)
    namespace: dict[str, Any] = {}
    exec("\n".join(sorted(imports)), namespace)  # noqa: S102
    written = eval(source, namespace)  # noqa: S307

    assert name == "RenameModelWithGeneratedNames"
    for operation in (rebuilt, written):
        assert type(operation) is RenameModelWithGeneratedNames
        assert (operation.old_name, operation.new_name) == ("HostedRunAbsence", "HostedRunRecheck")
        assert operation.generated == rename.generated
        assert operation.deconstruct() == (name, args, kwargs)
    assert "pkey" in rename.generated


@pytest.mark.django_db
def test_weather_receipt_rename_emits_no_sql_when_database_routing_denies_it(
    settings: LazySettings,
) -> None:
    class ReadOnlyRouter:
        def allow_migrate(self, _db: str, _app_label: str, **_hints: object) -> bool:
            return False

    settings.DATABASE_ROUTERS = [ReadOnlyRouter()]
    loader = MigrationLoader(None)
    rename = next(
        operation
        for operation in loader.get_migration(*WITH_RECHECKS).operations
        if isinstance(operation, migrations.RenameModel)
    )
    before = loader.project_state([BEFORE_RECHECKS])
    after = before.clone()
    rename.state_forwards(WITH_RECHECKS[0], after)

    with connection.schema_editor(collect_sql=True, atomic=False) as editor:
        rename.database_forwards(WITH_RECHECKS[0], editor, before, after)
    assert editor.collected_sql == []
