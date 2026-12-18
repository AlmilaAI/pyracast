from datetime import timedelta

import pytest
from django.conf import LazySettings
from django.db import IntegrityError, connection, transaction
from psycopg import sql

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    HostedRunRecheck,
)
from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.retrospective_runtime import compute_retrospective
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from tests.support.forecast_replay import DAY, READ_AT, replay_plant
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import LIVE_SLOT, capacity_of
from tests.support.migrations import forward, historical_rows, migrate_schema

pytestmark = pytest.mark.django_db(transaction=True)


def _raw_runs() -> list[tuple[object, ...]]:
    with connection.cursor() as cursor:
        cursor.execute("""SELECT id,sha256,array_send(ghi),array_send(dni),array_send(dhi),
        array_send(temperature_2m),array_send(wind_speed_10m), request
        FROM hosted_weather_hostedrun ORDER BY id""")
        return list(cursor.fetchall())


def test_migration_preserves_immutable_runs_and_recorded_editions(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    replay.register()
    midnight = LIVE_SLOT.replace(hour=0, minute=0)
    fixed = []
    for days in (6, 5):
        values: list[float | None] = [0.0 if days == 6 else None] * 24
        values[10] = None
        fixed.append(
            HostedRun(
                model="icon_global",
                kind="fixed_24h",
                latitude=39,
                longitude=35,
                mode="paid",
                first_hour=midnight - days * DAY,
                hour_count=24,
                cell_latitude=39,
                cell_longitude=35,
                elevation_m=1000,
                ghi=values,
                dhi=values,
                dni=values,
                temperature_2m=values,
                wind_speed_10m=[0.0] * 24,
                request={"params": [["generation", "prior"]]},
                fetched_at=midnight,
                sha256="b" * 64,
            )
        )
    seed_hosted_runs(fixed)
    replay.morning()
    replay.at(READ_AT)
    unit = compute_retrospective(
        replay.plant,
        replay.facts,
        capacity_of(replay.plant),
        LIVE_SLOT + timedelta(minutes=1),
        READ_AT,
        lambda: 0,
    )
    (retrospective,) = unit.rows
    assert retrospective.status == "issued"
    retrospective.save()
    before = list(MethodIssue.objects.order_by("pk").values())
    facts = list(PlantMethodFacts.objects.values())
    assert {row["origin"] for row in before} == {"live", "retrospective"}
    try:
        apps = migrate_schema(("hosted_weather", "0004_weather_history_rechecks"))
        historical_rows(apps, HostedRunRecheck).update_or_create(
            latitude=39,
            longitude=35,
            mode="paid",
            model="icon_global",
            kind="single_run",
            first_hour=midnight,
            defaults={"recorded_at": READ_AT},
        )
        arrays = _raw_runs()
    finally:
        forward()
    assert arrays == _raw_runs()
    assert list(MethodIssue.objects.order_by("pk").values()) == before
    assert list(PlantMethodFacts.objects.values()) == facts
    assert HostedRunRecheck.objects.get(
        first_hour=midnight, model="icon_global"
    ).contract_sha256 == contract_sha256("paid", "icon_global", "single_run")
    for run in HostedRun.objects.select_related("evidence", "availability"):
        assert run.evidence.legacy
        assert run.evidence.received_at is None
        assert run.evidence.contract["recorded_request"] == run.request
        assert run.evidence.contract_sha256 == contract_sha256(run.mode, run.model, run.kind)
        assert run.availability.available_at == run.fetched_at
    assert list(
        HostedRunEvidence.objects.filter(run__kind="fixed_24h")
        .order_by("run_id")
        .values_list("ghi_mask", flat=True)
    ) == ["fffbff", "000000"]
    for row in MethodIssue.objects.all():
        result = prepare_recorded_issue(row)
        assert recorded_inputs_match(row, result)
        assert result.manifest["history_sha256"] == row.inputs["history_sha256"]
        assert result.target_runs[row.target_date.isoformat()] == row.inputs["target_runs"]
        assert any(run.kind == "fixed_24h" for run in result.inputs.history)
    assert verified_plan_replays(replay.plant.pk, {retrospective.pk}) == {
        retrospective.pk: retrospective.diagnostics["configuration_assumed"]
    }
    for model in (HostedRun, HostedRunEvidence, HostedRunAvailability):
        table = sql.Identifier(model._meta.db_table)
        column = sql.Identifier(str(model._meta.pk.column))
        for query in (
            sql.SQL("UPDATE {} SET {}={}").format(table, column, column),
            sql.SQL("DELETE FROM {}").format(table),
        ):
            with (
                pytest.raises(IntegrityError, match="immutable"),
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(query)


def test_migration_backfill_and_reconcile_preserve_runs_availability_and_replays(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.hosted_weather.contracts import (
        contract_digest,
        evidence_values,
        run_contract_fields,
    )
    from pyracast.hosted_weather.models import WeatherGridChange
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.rows import row_sha256, row_values
    from pyracast.method_forecasts.grid_cells import reconcile_weather_grid_changes
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.notifications.models import NotificationDelivery
    from pyracast.openmeteo.series import HourWindow, Model, Point
    from pyracast.regions.models import Region
    from tests.support.method_issues import neutral_plant
    from tests.support.weather_acquisitions import START, series

    replay = replay_plant(monkeypatch, settings)
    replay.register()
    replay.morning()
    assert MethodIssue.objects.filter(origin="live").exists()
    other, _ = neutral_plant(monkeypatch, label="suspended")
    Region.objects.filter(pk=other.region.pk).update(status="suspended", deleted_at=READ_AT)
    assert Region.objects.filter(latitude=39, longitude=35).count() == 2
    replay.at(READ_AT)

    def preserved_weather() -> tuple[object, ...]:
        return (
            _raw_runs(),
            *(
                list(model.objects.order_by("pk").values())
                for model in (HostedRunEvidence, HostedRunAvailability)
            ),
        )

    def preserved_records() -> tuple[object, ...]:
        return tuple(
            list(model.objects.order_by("pk").values())
            for model in (
                PlantMethodFacts,
                MethodIssue,
                NotificationDelivery,
                MethodSlotJob,
                Region,
            )
        )

    before_records = preserved_records()
    try:
        migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        ids = []
        for index in range(8):
            start = START + index * DAY
            item = HistoryItem(
                Model.ICON_GLOBAL, "single_run", start, HourWindow(start, start + 3 * DAY)
            )
            reply = series(
                item,
                start + DAY,
                "latitude" if index in (1, 2, 3, 4, 6) else "",
                point=Point(41, 34),
            )
            fields = row_values(item, reply)
            if index == 3:
                fields["elevation_m"] = 50000
            if index == 4:
                fields["request"]["params"].append(["elevation", "0"])
            row = HostedRun.objects.create(**fields, sha256=row_sha256(fields))
            ids.append(row.pk)
            evidence = HostedRunEvidence(
                run=row, **evidence_values(row, received_at=None if index < 2 else start + DAY)
            )
            if index == 5:
                evidence.contract_sha256 = "f" * 64
            if index == 6:
                evidence.contract["processing_generation"] = "archive"
                evidence.contract_sha256 = contract_digest(
                    {
                        key: value
                        for key, value in evidence.contract.items()
                        if key not in run_contract_fields(row)
                    }
                )
            evidence.save()
            HostedRunAvailability.objects.create(run=row, available_at=start + 2 * DAY)
        before_weather = preserved_weather()
    finally:
        forward()
    assert (preserved_weather(), preserved_records()) == (before_weather, before_records)
    assert list(
        WeatherGridChange.objects.order_by("before_id").values_list(
            "before_id", "after_id", "detected_at"
        )
    ) == [(ids[0], ids[1], START + 2 * DAY), (ids[2], ids[7], START + 8 * DAY)]
    summary = reconcile_weather_grid_changes()
    assert (summary.created, summary.existing, summary.unchanged) == (0, 2, 1)
    assert summary.invalid_metadata == summary.incompatible_request == 1
    assert summary.incompatible_contract >= 1
    assert summary.single_run_series >= 1
    assert (preserved_weather(), preserved_records()) == (before_weather, before_records)
    for issue in MethodIssue.objects.all():
        prepared = prepare_recorded_issue(issue)
        assert recorded_inputs_match(issue, prepared)
        assert prepared.manifest["history_sha256"] == issue.inputs["history_sha256"]
        assert prepared.target_runs[issue.target_date.isoformat()] == issue.inputs["target_runs"]
