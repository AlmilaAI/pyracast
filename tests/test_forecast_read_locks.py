from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from typing import Any, cast

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import Model
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.connections.models import ProviderAccount
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.history import plant_outlook
from pyracast.plants.models import Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, System, declared_start
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 10)
SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"


def plant_path(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/"


@pytest.mark.parametrize("model", [Region, Plant, ProviderAccount])
def test_forecast_reads_do_not_wait_for_row_locks_held_elsewhere(
    series_reads: SeriesReads, model: type[Model]
) -> None:
    system, plant = series_reads.system, series_reads.plant
    series_reads.issue(1)
    pk = {Region: system.region.pk, Plant: plant.pk, ProviderAccount: system.account.pk}[model]
    client = Client()
    client.force_login(system.member)
    with row_locked_elsewhere(model, pk), short_lock_timeout():
        plant_response = client.get(plant_path(system, plant), {"date": DAY.isoformat()})
    assert plant_response.status_code == 200
    assert plant_response.json()["result"] is not None


@pytest.mark.parametrize("offset", [-3, 0, 1])
def test_forecast_reads_run_on_one_read_only_snapshot_without_row_locks(
    series_reads: SeriesReads, offset: int
) -> None:
    series_reads.issue(offset)
    with CaptureQueriesContext(connection) as queries:
        response = series_reads.client.get(
            series_reads.path("forecast"), {"date": local_day(offset).isoformat()}
        )
    assert response.status_code == 200
    statements = [query["sql"] for query in queries.captured_queries]
    assert not [sql for sql in statements if "FOR UPDATE" in sql or "FOR SHARE" in sql]
    assert SNAPSHOT in statements


def _incident(system: System, plant: Plant) -> None:
    start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Outage",
        notes="",
        starts_at=start + timedelta(hours=9),
        ends_at=None,
        # 40 of 92 MWp scales the 120 MW issue below its 76 MW export cap.
        available_dc_mw=40,
        available_inverter_mw=None,
        available_export_mw=None,
    )


def _revision(system: System, plant: Plant) -> None:
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            mounting_type="fixed",
            name="Revised",
            inverter_capacity_mw=260,
        ),
    )


WRITERS: dict[str, Callable[[System, Plant], object]] = {
    "incident": _incident,
    "revision": _revision,
    "suspension": lambda system, _: Region.objects.filter(pk=system.region.pk).update(
        status="suspended"
    ),
    "account": lambda system, _: ProviderAccount.objects.filter(pk=system.account.pk).update(
        enabled=False
    ),
    "membership": lambda system, _: Membership.objects.filter(
        user=system.member, tenant=system.tenant
    ).delete(),
}


def _paused_read(system: System, plant: Plant, reached: Event, resume: Event) -> dict[str, object]:
    def pause_at_incidents(execute: Any, sql: str, *args: Any) -> Any:
        if '"incidents_' in sql and not reached.is_set():
            reached.set()
            assert resume.wait(timeout=10)
        return execute(sql, *args)

    try:
        with connection.execute_wrapper(pause_at_incidents):
            return plant_outlook(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                target_date=DAY,
                resolution_minutes=60,
            )
    finally:
        connection.close()


@pytest.mark.parametrize("writer", sorted((*WRITERS, "publication")))
def test_open_forecast_read_lets_writers_commit_and_keeps_its_snapshot(
    monkeypatch: pytest.MonkeyPatch, series_reads: SeriesReads, writer: str
) -> None:
    system, plant = series_reads.system, series_reads.plant
    scope = (
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
    )
    original = series_reads.issue(1)
    original_configuration = plant.current_configuration_id
    reached, resume = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader: Future[dict[str, object]] = pool.submit(
            _paused_read, system, plant, reached, resume
        )
        try:
            assert reached.wait(timeout=10)
            with short_lock_timeout():
                if writer == "publication":
                    series_reads.issue(1, issued_at=NOW + timedelta(seconds=1), power_mw=60)
                else:
                    WRITERS[writer](system, plant)
        finally:
            resume.set()
        during = reader.result(timeout=10)
    during_result = cast(dict[str, Any], during["result"])
    assert during["configuration_id"] == original_configuration
    assert original.payloads is not None
    assert during_result["energy_mwh"] == original.payloads["60"]["energy_mwh"]
    assert during["outage_scenario"] is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
    if writer == "membership":
        with pytest.raises(PermissionDenied):
            plant_outlook(*scope, target_date=DAY, resolution_minutes=60)
        return
    after = plant_outlook(*scope, target_date=DAY, resolution_minutes=60)
    if writer == "incident":
        normal = cast(dict[str, Any], after["result"])
        scenario = cast(dict[str, Any], after["outage_scenario"])
        assert scenario["result"]["energy_mwh"] < normal["energy_mwh"]
    elif writer == "publication":
        after_result = cast(dict[str, Any], after["result"])
        assert after_result["energy_mwh"] == 60 * 24
    elif writer == "revision":
        assert after["configuration_id"] == original_configuration
        after_result = cast(dict[str, Any], after["result"])
        assert "previous_configuration" in after_result["quality_flags"]
    else:
        assert after["result"] == during["result"]
