from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from django.conf import LazySettings
from django.db import connection

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    HostedRunRecheck,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from tests.support.forecast_replay import replay_plant
from tests.support.method_issues import LIVE_SLOT
from tests.support.migrations import forward, historical_rows, migrate_schema, table_columns
from tests.support.weather_accounts import history_calls, seed_calls
from tests.support.weather_acquisitions import FIXED, POINT, purchase, series

pytestmark = pytest.mark.django_db(transaction=True)


def _inventory() -> list[object]:
    return [
        list(model._default_manager.order_by("pk").values())
        for model in (
            HostedRun,
            HostedRunAvailability,
            HostedRunEvidence,
            MethodIssue,
            PlantMethodFacts,
        )
    ]


def _named(start: datetime) -> HistoryItem:
    return HistoryItem(Model.ICON_GLOBAL, "single_run", start, HourWindow(start, start + 3 * DAY))


def test_migration_preserves_confirmed_dates_and_reopens_only_unverified_history(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    fixture = replay_plant(monkeypatch, settings)
    fixture.register()
    fixture.morning()
    now = LIVE_SLOT + timedelta(minutes=1)
    fixture.at(now)
    midnight = now.replace(hour=0, minute=0)
    null_run = _named(midnight - 8 * DAY)
    repair = _named(midnight - 5 * DAY)
    observed = now - DAY
    covered = _named(midnight - 7 * DAY)
    for version, variant in enumerate(("unusable", ""), 1):
        assert (
            store_series(
                covered,
                series(covered, observed, variant),
                POINT,
                version=version,
                clock=lambda: observed,
            )
            == "stored"
        )
    assert (
        store_series(
            null_run, series(null_run, observed, "unusable"), POINT, clock=lambda: observed
        )
        == "stored"
    )
    occupied = replace(FIXED, model=Model.GFS_GLOBAL)
    complete = replace(_named(midnight), model=Model.ECMWF_AIFS025_SINGLE)
    for extra in (occupied, complete):
        assert store_series(extra, series(extra, now), POINT, clock=lambda: now) == "stored"
    seed_calls(month=now.date().replace(day=1), calls=11)
    before = _inventory()
    due = now + timedelta(hours=1)

    def key(item: HistoryItem) -> str:
        return f"{item.model}/{item.kind}/{item.window.start.isoformat()}"

    young = replace(_named(midnight), model=Model.ECMWF_IFS025)
    expired = _named(midnight - 3 * DAY)
    try:
        apps = migrate_schema(("hosted_weather", "0005_hosted_weather_contracts_and_availability"))
        for item in (null_run, repair, covered):
            historical_rows(apps, HostedRunRecheck).create(
                latitude=39,
                longitude=35,
                mode="paid",
                model=item.model,
                kind=item.kind,
                first_hour=item.window.start,
                contract_sha256=contract_sha256("paid", item.model, item.kind),
                recorded_at=observed,
            )
        apps.get_registered_model("hosted_weather", "WeatherHistoryLoad")._default_manager.create(
            plant_id=fixture.plant.pk,
            region_revision=1,
            latitude=39,
            longitude=35,
            mode="paid",
            first_day=observed.date(),
            until=now,
            planned=5,
            status="cancelled",
            created_at=observed,
            finished_at=now,
            set_aside={
                key(occupied): {"recheck_at": due.isoformat()},
                key(complete): {"deferred_until": due.isoformat()},
                key(replace(occupied, model=Model.ECMWF_IFS025)): {
                    "recovered_at": observed.isoformat()
                },
                key(FIXED): {"recheck_at": due.isoformat()},
                key(young): {"deferred_until": due.isoformat()},
                key(expired): {"deferred_until": observed.isoformat()},
                key(repair): {"recovered_at": observed.isoformat()},
            },
        )
    finally:
        migrate_schema(("hosted_weather", "0006_weather_acquisition_coordination"))
        assert "set_aside" not in table_columns("hosted_weather_weatherhistoryload")
        forward()
    assert _inventory() == before
    assert history_calls() == 11
    for extra in (occupied, complete):
        assert not HostedRunRecheck.objects.filter(
            first_hour=extra.window.start, model=extra.model
        ).exists()
    assert "hosted_weather_weatherhistoryload" not in connection.introspection.table_names()
    for item, cause, deadline in [
        (covered, "", None),
        (null_run, "mature_unusable_stored", observed + 30 * DAY),
        (young, "young_deferral", due),
        (FIXED, "legacy_ambiguous_recheck", now),
        (repair, "legacy_ambiguous_recheck", now),
    ]:
        receipt = HostedRunRecheck.objects.get(first_hour=item.window.start, model=item.model)
        assert (receipt.cause, receipt.due_at, receipt.recovery_observed_at) == (
            cause,
            deadline,
            None,
        )
    assert not HostedRunRecheck.objects.filter(first_hour=expired.window.start).exists()
    issues = list(MethodIssue.objects.filter(status="issued"))
    assert issues
    original = recorded_call(issues[0])
    future = replace(original, as_of=now)
    baseline = future.prepare()
    attempt = purchase(repair, now)
    result = settle_acquisition_attempt(attempt.token, series(repair, now), clock=lambda: now)
    assert result.stored_run_id
    assert result.item.due_at is None
    changed = replace(future, weather_ids=[*future.weather_ids, result.stored_run_id]).prepare()
    assert {run.day for run in changed.inputs.history if run.initialised_at == repair.run_time} == {
        repair.window.start.date() + i * DAY for i in (1, 2)
    }
    assert baseline.manifest["history_sha256"] != changed.manifest["history_sha256"]
    for issue in issues:
        assert recorded_inputs_match(issue, recorded_call(issue).prepare())
