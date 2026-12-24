from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecasts.intraday import native_actual_snapshots
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.plants import incident_forecasts
from pyracast.plants.forecasting import forecast_payload
from pyracast.plants.transfer import transfer_model
from tests.support.domain import NOW
from tests.support.errors import raises_code
from tests.support.method_issues import rows_at
from tests.support.plant_operations import make_provider_plant, publish_snapshot, snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 10)


@pytest.mark.parametrize("snapshot_count", [1, 24])
def test_snapshot_selection_loads_only_coverage_owners(
    monkeypatch: pytest.MonkeyPatch, snapshot_count: int
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    snapshots = []
    for index in range(snapshot_count):
        snapshot = snapshot_for(
            system,
            DAY,
            collected_at=NOW - timedelta(hours=snapshot_count - index),
            source_kind="estimated_actuals",
        )
        snapshot.job.endpoint = "estimated_actuals"
        snapshot.job.save(update_fields=("endpoint",))
        if index:
            snapshot.normalized_intervals = snapshot.normalized_intervals[24:]
        snapshots.append(publish_snapshot(snapshot))
    start, end = local_day_bounds(DAY, system.binding.timezone)
    with CaptureQueriesContext(connection) as queries:
        selected = native_actual_snapshots(system.binding, start, end, NOW)
    expected = [snapshots[-1].pk, snapshots[0].pk] if snapshot_count > 1 else [snapshots[0].pk]
    assert [row.pk for row in selected] == expected
    assert len(queries) == 2
    assert '"normalized_intervals"' not in queries[0]["sql"]
    assert '"raw_payload"' not in queries[0]["sql"]


def test_selection_outside_a_snapshot_rejects_a_source_revoked_between_its_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    snapshot = snapshot_for(system, DAY, collected_at=NOW, source_kind="estimated_actuals")
    snapshot.job.endpoint = "estimated_actuals"
    snapshot.job.save(update_fields=("endpoint",))
    publish_snapshot(snapshot)
    start, end = local_day_bounds(DAY, system.binding.timezone)

    def revoke_before_payload_read(
        execute: Callable[[str, Any, bool, dict[str, Any]], Any],
        sql: str,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        if sql.startswith("SELECT") and '"normalized_intervals"' in sql:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(revoke_elsewhere).result(timeout=10)
        return execute(sql, params, many, context)

    def revoke_elsewhere() -> None:
        try:
            CollectionJob.objects.filter(pk=snapshot.job_id).update(status="failed")
        finally:
            connection.close()

    with (
        connection.execute_wrapper(revoke_before_payload_read),
        raises_code("forecast_sources_changed"),
    ):
        native_actual_snapshots(system.binding, start, end, NOW)


def test_ended_incident_still_produces_completed_day_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    day = NOW.date() - timedelta(days=1)
    snapshot = publish_snapshot(snapshot_for(system, day, power_kw=0.2))
    start, _ = local_day_bounds(day, system.binding.timezone)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="panels",
        title="Disconnected panels",
        notes="",
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    configuration = plant.current_configuration
    assert configuration is not None
    normal = forecast_payload(
        configuration,
        snapshot,
        None,
        day,
        60,
        model_version=transfer_model(configuration, None, rows_at(plant.pk, snapshot.collected_at)),
        rows=rows_at(plant.pk, snapshot.collected_at),
    )
    outlook: dict[str, Any] = {
        "result": normal,
        "configuration_id": configuration.pk,
        "plant_id": plant.pk,
        "calibration_id": None,
    }
    scenario = incident_forecasts.incident_scenario(outlook, day, 60, timezone.now()).scenario
    assert scenario is not None
    intervals = cast(list[dict[str, Any]], normal["intervals"])
    [stopped] = [row for row in intervals if row["start"] == start.isoformat()]
    assert stopped["energy_mwh"] > 0
    assert cast(dict[str, Any], scenario["result"])["energy_mwh"] == pytest.approx(
        normal["energy_mwh"] - stopped["energy_mwh"]
    )
