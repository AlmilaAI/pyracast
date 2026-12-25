import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from io import StringIO
from threading import Event
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.errors import DomainError, ErrorCode
from tests.support.hosted_weather import seed_hosted_run
from tests.support.late_morning import LATE
from tests.support.method_issues import (
    HISTORY_FROM,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.method_issues import (
    LIVE_SLOT as SLOT,
)
from tests.support.morning import CATCH_UP, DAY, REFERENCE, Morning, morning_version
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def test_configuring_existing_technical_details_refuses_capacity_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(
        CommandError,
        match=r"capacity changes are made in the plant's capacity list\.",
    ):
        call_command(
            "configure_plant",
            "--username",
            system.member.username,
            "--region-id",
            str(system.region.pk),
            "--plant-id",
            str(plant.pk),
            "--name",
            "Plant",
            "--mounting-type",
            "tracking",
            "--production-start",
            HISTORY_FROM.isoformat(),
            "--dc-capacity-mw",
            "5",
            stdout=StringIO(),
        )


def test_creating_a_plant_requires_both_capacity_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import Plant

    system, _ = neutral_plant(monkeypatch)
    plants = Plant.objects.count()
    with pytest.raises(
        CommandError,
        match=r"Plant configuration failed: supply panel capacity and grid export limit\.",
    ):
        call_command(
            "configure_plant",
            "--username",
            system.member.username,
            "--region-id",
            str(system.region.pk),
            "--name",
            "Second plant",
            "--mounting-type",
            "fixed",
            "--production-start",
            HISTORY_FROM.isoformat(),
            "--dc-capacity-mw",
            "5",
            stdout=StringIO(),
        )
    assert Plant.objects.count() == plants


def test_status_replays_the_same_inputs_after_another_run_is_stored(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    received = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    deliver_method_issue(job.pk)

    flags = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    output = StringIO()
    call_command("forecast_method_status", *flags, stdout=output)
    report = json.loads(output.getvalue())
    assert set(report) == {"facts_revision", "capacity_revision", "slots"}
    assert (
        report["capacity_revision"]
        == MethodIssue.objects.get(
            plant=plant, reference_at=SLOT, target_date=SLOT.date()
        ).capacity.revision
    )
    assert report["facts_revision"] == 1
    assert report["slots"][0]["attempts"] == 0
    assert len(report["slots"][0]["checks"]) == 1
    assert len(report["slots"][0]["issues"]) == 3
    assert {row["status"] for row in report["slots"][0]["issues"]} == {"issued"}
    assert {row["origin"] for row in report["slots"][0]["issues"]} == {"live"}

    day = SLOT.date()
    target_days = [[day.isoformat()], [(day + timedelta(days=i)).isoformat() for i in (1, 2)]]
    method_inputs = {
        tuple(target.isoformat() for target in inputs.target_days): json.loads(
            canonical_json(asdict(inputs))
        )
        for inputs in received
    }

    def export(expected_digests: tuple[bool, bool]) -> dict[str, object]:
        stream = StringIO()
        call_command(
            "forecast_method_status", *flags, "--export-inputs", SLOT.isoformat(), stdout=stream
        )
        replay = json.loads(stream.getvalue())
        assert replay["digests_equal"] is all(expected_digests)
        assert [call["target_days"] for call in replay["calls"]] == target_days
        for call, expected in zip(replay["calls"], expected_digests, strict=True):
            assert call["digests_equal"] is expected
            assert call["pins"]["target_days"] == call["target_days"]
            assert call["revisions"]["facts"][1] > 0
            assert call["units"]["energy_mwh"] == "MWh"
            assert call["units"]["ghi_wm2"] == "W/m²"
            assert call["weather_sources"]
            for source in call["weather_sources"]:
                assert {
                    "version",
                    "sha256",
                    "availability__available_at",
                    "evidence__ghi_mask",
                    "evidence__dni_mask",
                    "evidence__dhi_mask",
                    "evidence__temperature_2m_mask",
                    "evidence__wind_speed_10m_mask",
                } <= source.keys()
            for reading in call["meter_sources"]:
                assert {
                    "observation",
                    "snapshot",
                    "available_at",
                    "recorded_at",
                    "quality",
                } <= reading.keys()
        assert all(call["inputs"]["slot_at"] == SLOT.isoformat() for call in replay["calls"])
        assert [call["inputs"] for call in replay["calls"]] == [
            method_inputs[tuple(days)] for days in target_days
        ]
        return dict(replay)

    before = export((True, True))
    later = SLOT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    seed_hosted_run(
        model="icon_global",
        kind="fixed_24h",
        first_hour=datetime.combine(HISTORY_FROM, time.min, UTC),
        hour_count=24,
        latitude=39,
        longitude=35,
        mode="paid",
        cell_latitude=39,
        cell_longitude=35,
        elevation_m=1000,
        ghi=[400.0] * 24,
        dni=[500.0] * 24,
        dhi=[100.0] * 24,
        temperature_2m=[15.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=SLOT - timedelta(minutes=1),
        sha256="f" * 64,
    )
    deliver_method_issue(pending_slot(plant, later).pk)
    assert export((True, True)) == before
    same_day = MethodIssue.objects.get(plant=plant, slot_at=SLOT, target_date=day, origin="live")
    same_day.inputs["history_sha256"] = "0" * 64
    with transaction.atomic():
        MethodIssue.objects.filter(pk=same_day.pk).delete()
        same_day.save(force_insert=True)
    export((False, True))


def exported(system: Any, plant: Any) -> dict[str, Any]:
    stream = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--export-inputs",
        SLOT.isoformat(),
        stdout=stream,
    )
    return dict(json.loads(stream.getvalue()))


def facts_digest_by_hand(*facts: tuple[str, float, float]) -> str:
    listed = [
        {"first_day": day, "dc_mw": dc_mw, "export_limit_mw": export_limit_mw}
        for day, dc_mw, export_limit_mw in facts
    ]
    text = json.dumps(listed, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def test_an_issue_without_outages_pins_none_and_the_digest_of_its_dated_facts(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)

    issues = MethodIssue.objects.filter(plant=plant, slot_at=SLOT).order_by("target_date")
    first_row, grown = ("2025-11-01", 92.0, 70.0), ("2026-11-30", 100.0, 76.0)
    today = facts_digest_by_hand(first_row)
    days_ahead = facts_digest_by_hand(first_row, grown)
    assert [
        (row.inputs["incident_revision_ids"], row.inputs["facts_sha256"]) for row in issues
    ] == [([], today), ([], days_ahead), ([], days_ahead)]
    assert exported(system, plant)["digests_equal"] is True

    same_day = issues[0]
    same_day.inputs["facts_sha256"] = "0" * 64
    with transaction.atomic():
        MethodIssue.objects.filter(pk=same_day.pk).delete()
        same_day.save(force_insert=True)
    replay = exported(system, plant)
    assert replay["digests_equal"] is False
    assert [call["digests_equal"] for call in replay["calls"]] == [False, True]

    same_day.inputs = {
        key: value
        for key, value in same_day.inputs.items()
        if key not in ("incident_revision_ids", "facts_sha256")
    }
    with transaction.atomic():
        MethodIssue.objects.filter(pk=same_day.pk).delete()
        same_day.save(force_insert=True)
    assert exported(system, plant)["digests_equal"] is True


def test_a_replay_reads_the_outage_revision_its_issue_read_not_one_inserted_later(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.local_time import local_day_bounds
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue, ProductionObservation

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    received = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    hour = timedelta(hours=1)
    yesterday, _ = local_day_bounds(SLOT.date() - timedelta(days=1), system.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - 2 * hour)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=yesterday + index * hour,
            ends_at=yesterday + (index + 1) * hour,
            energy_mwh=5.0,
            source="Plant meter",
            recorded_by=system.member,
        )
        for index in range(9, 15)
    )
    client = Client()
    client.force_login(system.member)
    response = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/",
        {
            "kind": "grid",
            "title": "Grid stopped",
            "starts_at": (yesterday + 10 * hour).isoformat(),
            "ends_at": (yesterday + 11 * hour).isoformat(),
            "effect": "plant_stopped",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    read = IncidentRevision.objects.get(incident_id=response.json()["id"])
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    issued_hours = [index for index in range(9, 15) if index != 10]
    for inputs in received:
        assert [meter.start for meter in inputs.meter] == [
            yesterday + index * hour for index in issued_hours
        ]

    monkeypatch.setattr(timezone, "now", lambda: SLOT - hour)
    IncidentRevision.objects.create(
        incident_id=read.incident_id,
        revision=2,
        snapshot=read.snapshot | {"ends_at": (yesterday + 13 * hour).isoformat()},
        actor=system.member,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT + hour)
    replay = exported(system, plant)

    assert replay["digests_equal"] is True
    issued = {
        tuple(day.isoformat() for day in inputs.target_days): json.loads(
            canonical_json(asdict(inputs))
        )
        for inputs in received
    }
    assert [call["inputs"] for call in replay["calls"]] == [
        issued[tuple(call["target_days"])] for call in replay["calls"]
    ]
    pins = MethodIssue.objects.filter(plant=plant, slot_at=SLOT).values_list("inputs", flat=True)
    assert [inputs["incident_revision_ids"] for inputs in pins] == [[read.pk]] * 3


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--days", "1"), "--days requires --arrivals"),
        (("--arrivals", "--days", "0"), "between 1 and 92"),
        (("--arrivals", "--days", "93"), "between 1 and 92"),
        (("--arrivals", "--export-inputs", SLOT.isoformat()), "cannot be combined"),
        (("--arrivals", "--retrospective", "trial"), "cannot be combined"),
    ],
)
def test_arrivals_refuses_invalid_options(
    monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], message: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    with pytest.raises(CommandError, match=message) as error:
        call_command(
            "forecast_method_status",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            *args,
        )
    assert error.value.returncode == 2


@pytest.mark.parametrize(("minute", "last_day"), [(24, "2026-12-02"), (25, "2026-12-03")])
def test_arrivals_reports_only_completed_mornings(
    monkeypatch: pytest.MonkeyPatch, minute: int, last_day: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 3, 9, minute, tzinfo=UTC))
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--arrivals",
        "--days",
        "1",
        stdout=output,
    )
    result = json.loads(output.getvalue())
    assert result["mornings"]["last"].startswith(last_day)
    assert result["mornings"]["days"] == 1
    assert result["mornings"]["with_job"] == 0


@pytest.mark.parametrize("current_zone", ["Europe/Istanbul", "America/Los_Angeles"])
def test_arrivals_counts_checks_and_horizon_recovery(
    monkeypatch: pytest.MonkeyPatch, current_zone: str
) -> None:
    from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob

    system, plant = neutral_plant(monkeypatch)
    system.region.timezone = current_zone
    system.region.save(update_fields=("timezone",))
    reference = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: reference.replace(hour=9, minute=25))
    job = MethodSlotJob.objects.create(plant=plant, slot_at=reference, available_at=reference)
    for minutes, outcome in ((0, "partial"), (10, "complete")):
        at = reference + timedelta(minutes=minutes)
        MethodCheck.objects.create(
            job=job,
            check_at=at,
            started_at=at,
            finished_at=at,
            runs=[
                {
                    "member": "icon_global",
                    "run": datetime(2026, 12, 3, tzinfo=UTC).isoformat(),
                    "day": "2026-12-04",
                    "outcome": outcome,
                    "version": 1,
                    "requested": True,
                },
                {
                    "member": "icon_global",
                    "run": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
                    "day": "2026-12-04",
                    "outcome": "complete",
                    "version": 1,
                    "requested": False,
                },
            ],
            issued=[],
            late_days=[],
            meter_day_complete=False,
        )
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--arrivals",
        "--days",
        "1",
        stdout=output,
    )
    gate = json.loads(output.getvalue())["members"]["icon_global"]["gate"]
    assert gate["requests"] == {"count": 2, "of_checks": 2}
    assert gate["outcomes"]["partial"] == 1
    assert gate["outcomes"]["complete"] == 1
    assert gate["horizons"]["tomorrow"]["of"] == 1
    assert gate["horizons"]["tomorrow"]["complete_at"]["05:50"] == 1


def test_arrivals_summary_reads_only_four_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.orchestration.forecast_arrivals import arrivals

    _, plant = neutral_plant(monkeypatch)
    plant = type(plant).objects.select_related("region").get(pk=plant.pk)
    now = datetime(2026, 12, 3, 9, 25, tzinfo=UTC)
    with CaptureQueriesContext(connections["default"]) as captured:
        arrivals(plant, 30, now)
    assert len(captured) == 4
    assert all("hosted_weather_hostedrun" not in query["sql"] for query in captured)


def test_arrivals_horizon_buckets_are_disjoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
    from pyracast.orchestration.forecast_arrivals import arrivals

    _, plant = neutral_plant(monkeypatch)
    plant = type(plant).objects.select_related("region").get(pk=plant.pk)
    latest = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
    scenarios = (
        ((0, "held"),),
        ((0, "partial"), (10, "complete")),
        ((0, "empty"), (195, "empty")),
        ((0, "key_refused"),),
        ((0, "permanent_gap"),),
    )
    for offset, scenario in enumerate(scenarios):
        reference = latest - timedelta(days=offset)
        job = MethodSlotJob.objects.create(plant=plant, slot_at=reference, available_at=reference)
        run = reference.replace(hour=0, minute=0).isoformat()
        day = (reference.date() + timedelta(days=1)).isoformat()
        for minute, outcome in scenario:
            at = reference + timedelta(minutes=minute)
            MethodCheck.objects.create(
                job=job,
                check_at=at,
                started_at=at,
                finished_at=at,
                runs=[
                    {
                        "member": "icon_global",
                        "run": run,
                        "day": day,
                        "outcome": outcome,
                        "version": None,
                        "requested": outcome != "held",
                    }
                ],
                issued=[],
                late_days=[],
                meter_day_complete=False,
            )
    result = cast(dict[str, Any], arrivals(plant, 5, latest.replace(hour=9, minute=25)))
    horizon = result["members"]["icon_global"]["gate"]["horizons"]["tomorrow"]
    assert horizon["held_at_first_check"] == 1
    assert horizon["complete_at"]["05:50"] == 1
    assert horizon["missing_at_last_check"] == 2
    assert horizon["not_observed"] == 1
    assert (
        horizon["of"]
        == (
            horizon["held_at_first_check"]
            + sum(horizon["complete_at"].values())
            + horizon["missing_at_last_check"]
            + horizon["not_observed"]
        )
        == 5
    )


def test_arrivals_reads_mornings_recovered_by_a_late_check(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.cycle(LATE)
    morning.cycle(CATCH_UP[0] + DAY + timedelta(seconds=1))
    morning.now = LATE + DAY
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        morning.system.admin.username,
        "--plant-id",
        str(morning.plant.pk),
        "--arrivals",
        "--days",
        "2",
        stdout=output,
    )
    result = json.loads(output.getvalue())
    assert result["mornings"]["with_job"] == 2
    tomorrow = result["members"]["icon_global"]["gate"]["horizons"]["tomorrow"]
    assert (tomorrow["complete_at"]["08:55"], tomorrow["complete_at"]["06:25"]) == (1, 1)
    assert tomorrow["of"] == 2


def test_arrivals_counts_a_check_of_an_earlier_timetable(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
    from pyracast.orchestration.forecast_arrivals import arrivals

    _, plant = neutral_plant(monkeypatch)
    plant = type(plant).objects.select_related("region").get(pk=plant.pk)
    job = MethodSlotJob.objects.create(plant=plant, slot_at=REFERENCE, available_at=REFERENCE)
    checked_at = REFERENCE.replace(minute=55)
    MethodCheck.objects.create(
        job=job,
        check_at=checked_at,
        started_at=checked_at,
        finished_at=checked_at,
        runs=[
            {
                "member": "icon_global",
                "run": REFERENCE.replace(hour=0, minute=0).isoformat(),
                "day": (REFERENCE.date() + DAY).isoformat(),
                "outcome": "complete",
                "version": None,
                "requested": True,
            }
        ],
        issued=[],
        late_days=[],
        meter_day_complete=False,
    )

    result = cast(dict[str, Any], arrivals(plant, 1, REFERENCE.replace(hour=10)))

    tomorrow = result["members"]["icon_global"]["gate"]["horizons"]["tomorrow"]
    assert (tomorrow["complete_at"]["05:55"], tomorrow["of"]) == (1, 1)


def test_status_refuses_invalid_arguments_and_has_an_empty_initial_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    scope = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    for args, message in (
        (("--slots", "0"), "positive"),
        (("--export-inputs", "2026-11-28T06:50"), "UTC offset"),
        (("--export-inputs", SLOT.isoformat()), "No replayable inputs"),
    ):
        with pytest.raises(CommandError, match=message):
            call_command("forecast_method_status", *scope, *args)
    with pytest.raises(CommandError, match="not found"):
        call_command(
            "forecast_method_status",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk + 1),
        )
    with pytest.raises(CommandError, match="platform administrator"):
        call_command(
            "forecast_method_status",
            "--username",
            system.member.username,
            "--plant-id",
            str(plant.pk),
        )
    output = StringIO()
    call_command("forecast_method_status", *scope, stdout=output)

    from pyracast.plants.models import PublishedSeries

    today = SLOT.astimezone(ZoneInfo(system.region.timezone)).date()
    empty = json.loads(output.getvalue())
    first_day = today + timedelta(days=1)
    PublishedSeries.objects.create(
        plant=plant,
        first_day=first_day,
        series="open-blend-v2",
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the method forecast",
    )
    output = StringIO()
    call_command("forecast_method_status", *scope, stdout=output)
    assert (
        empty
        == json.loads(output.getvalue())
        == {"facts_revision": None, "capacity_revision": 1, "slots": []}
    )


def test_enrolment_refuses_invalid_facts_and_a_plant_trashed_after_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.operator import store_facts
    from pyracast.trash import trash_region

    system, plant = neutral_plant(monkeypatch)
    for altitude, reason, message in (
        (float("nan"), "Dated capacity", "altitude"),
        (1000.0, " ", "reason"),
    ):
        with pytest.raises(DomainError, match=message):
            store_facts(
                system.admin,
                plant,
                altitude,
                HISTORY_FROM,
                reason,
                expected_revision=0,
                region_revision=system.region.revision,
            )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    with pytest.raises(DomainError, match="no longer active"):
        store_facts(
            system.admin,
            plant,
            1000,
            HISTORY_FROM,
            "Dated capacity",
            expected_revision=0,
            region_revision=system.region.revision,
        )


def test_enrolment_refuses_a_busy_plant_and_surfaces_other_database_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import Tenant
    from pyracast.method_forecasts.operator import store_facts

    system, plant = neutral_plant(monkeypatch)
    locked, release = Event(), Event()

    def hold_workspace() -> None:
        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=system.tenant.pk)
                locked.set()
                assert release.wait(timeout=5)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as workers:
        holder = workers.submit(hold_workspace)
        try:
            assert locked.wait(timeout=5)
            with pytest.raises(DomainError) as error:
                store_facts(
                    system.admin,
                    plant,
                    1000,
                    HISTORY_FROM,
                    "Dated capacity",
                    expected_revision=0,
                    region_revision=system.region.revision,
                )
            assert error.value.code == ErrorCode.BUSY
        finally:
            release.set()
        holder.result(timeout=5)

    def connection_lost(**kwargs: object) -> None:
        raise OperationalError("Connection failed")

    monkeypatch.setattr(Tenant.objects, "select_for_update", connection_lost)
    with pytest.raises(OperationalError, match="Connection failed"):
        store_facts(
            system.admin,
            plant,
            1000,
            HISTORY_FROM,
            "Dated capacity",
            expected_revision=0,
            region_revision=system.region.revision,
        )


def test_the_registry_is_the_method_package_and_forecast_delegates_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method import method
    from pyracast.forecast_method.contract import MethodInput, MethodOutput, PlantFacts, Site
    from pyracast.method_forecasts import issue

    inputs = MethodInput(
        PlantFacts(Site(39, 35, 1000), "Europe/Istanbul", (), ()), SLOT, (), (), (), ()
    )

    def forecast(version: str, received: MethodInput) -> MethodOutput:
        assert received == inputs
        return MethodOutput(version, ())

    monkeypatch.setattr(method, "forecast", forecast)
    assert tuple(issue.VERSIONS) == (
        *method.VERSIONS,
        "open-blend-v5",
        "open-blend-v5-shared",
        "open-blend-v6",
        "open-blend-v7",
    )
    assert issue.forecast("open-blend-v2", inputs) == MethodOutput("open-blend-v2", ())


@pytest.mark.parametrize("after_issue", [True, False])
def test_issue_pins_equal_time_withdrawals_and_exports_replay_evidence(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, after_issue: bool
) -> None:
    from pyracast.metering.models import EpiasCollectionJob, MeterEdition
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.metering.scheduler import provider_plant
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.method_forecasts.status import export_inputs
    from tests.support.forecast_replay import replay_plant
    from tests.support.meter_acquisition import bind_projection
    from tests.support.metering import day_data, run_admitted_epias_job
    from tests.support.method_issues import LIVE_SLOT

    fixture = replay_plant(monkeypatch, settings)
    fixture.register()
    day = LIVE_SLOT.date() - timedelta(days=2)
    when = LIVE_SLOT - timedelta(hours=15)
    fixture.at(when)
    job = EpiasCollectionJob.objects.create(
        plant=fixture.plant,
        connection=fixture.connection,
        configuration=fixture.configuration,
        connection_revision=fixture.connection.revision,
        provider_plant=provider_plant(fixture.connection, "realtime_generation"),
        target_date=day,
        scheduled_for=when,
        available_at=when,
        background=True,
    )
    bind_projection(job)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=when)
    edition = MeterEdition.objects.get()
    if after_issue:
        fixture.morning()
    notice = withdraw_meter_edition(
        fixture.system.admin.pk,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=edition.period_start,
        ends_at=edition.period_start + timedelta(hours=1),
        notice_reference="confirmed",
        notice_sha256="1" * 64,
        reason="Cancelled",
        now=LIVE_SLOT,
    )
    if not after_issue:
        fixture.morning()
    expected = [] if after_issue else [notice.pk]
    assert fixture.issue_on(LIVE_SLOT.date()).inputs["meter_withdrawal_ids"] == expected
    exported = json.loads(canonical_json(export_inputs(fixture.plant, LIVE_SLOT)))
    assert exported["digests_equal"]
    for call in exported["calls"]:
        proof = call["meter_evidence"]
        assert proof["meter_withdrawal_ids"] == expected
        assert proof["editions"][0]["energy_unit"] == "MWh"
        assert proof["editions"][0]["readings"][0]["total_present"]
        (snapshot,) = proof["snapshots"]
        assert snapshot["complete"]
        assert len(snapshot["readings"]) == 24
        assert snapshot["target_date"] == day.isoformat()
        for row in proof["intervals"]:
            assert row["snapshot_id"] == snapshot["snapshot_id"]
            assert not {"target_date", "complete", "readings"} & row.keys()
        assert len(proof["intervals"]) == (24 if after_issue else 23)
        assert [row["energy_mwh"] for row in proof["intervals"]] == [1.5] * len(
            call["inputs"]["meter"]
        )
        assert all(
            row["receipt_id"] == edition.publication.receipt_id for row in proof["intervals"]
        )
        assert call["weather_availability"]
        for weather in call["weather_availability"]:
            assert weather["available_at"]
            assert weather["units"]["ghi"] == "W/m²"
            assert weather["missing"]["ghi"] == [v is None for v in weather["values"]["ghi"]]


def test_export_inputs_serializes_entered_decimal_observations_as_json_numbers(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from decimal import Decimal

    from django.core.files.uploadedfile import SimpleUploadedFile

    from pyracast.accounts.authorization import Member
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.method_forecasts.status import export_inputs
    from pyracast.plants.models import ProductionImportJob, ProductionObservation
    from pyracast.plants.production_import_jobs import review_action, upload
    from pyracast.plants.production_import_runtime import deliver_production_import
    from tests.support.forecast_replay import replay_plant
    from tests.support.method_issues import LIVE_SLOT

    fixture = replay_plant(monkeypatch, settings)
    fixture.register()
    day = LIVE_SLOT.date() - timedelta(days=2)
    when = LIVE_SLOT - timedelta(hours=15)
    fixture.at(when)
    csv_text = (
        "Start,End,Actual (MWh),Status,Source\n"
        f"{day.isoformat()} 10:00,{day.isoformat()} 11:00,0.0317925,valid,meter\n"
    )
    scope = (
        Member(fixture.system.member),
        fixture.system.tenant.pk,
        fixture.plant.region_id,
        fixture.plant.pk,
    )
    job, created = upload(*scope, SimpleUploadedFile("entered.csv", csv_text.encode()))
    assert created
    assert isinstance(job, ProductionImportJob)
    deliver_production_import(job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None)
    job.refresh_from_db()
    review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
    deliver_production_import(job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None)
    job.refresh_from_db()
    assert job.status == "succeeded", job.review

    obs = ProductionObservation.objects.get(plant=fixture.plant)
    assert isinstance(obs.energy_mwh, Decimal)
    assert obs.energy_mwh == Decimal("0.031793")

    fixture.morning()
    raw_export = export_inputs(fixture.plant, LIVE_SLOT)
    exported = json.loads(canonical_json(raw_export))
    assert exported["digests_equal"]
    observations = exported["calls"][0]["meter_evidence"]["observations"]
    assert len(observations) == 1
    assert isinstance(observations[0]["energy_mwh"], float)
    assert observations[0]["energy_mwh"] == 0.031793
