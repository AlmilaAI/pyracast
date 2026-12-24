import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from typing import TYPE_CHECKING, Literal

import httpx
import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.db import violated_constraint
from pyracast.forecast_method.contract import Member, MeterHour
from pyracast.hosted_weather.models import HostedRun
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import meter_digest
from pyracast.plants.models import PlantConfiguration, ProductionObservation
from pyracast.solar import daylight_window
from pyracast.update_clock import window_checks
from tests.support.domain import provider_key
from tests.support.hosted_weather import recorded_history
from tests.support.method_issues import (
    LIVE_SLOT as SLOT,
)
from tests.support.method_issues import (
    VERSION,
    capacity_of,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import collect_point, hold_run, weather

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayStatus, MethodInput, MethodOutput

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def no_provider_socket(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    recorded_access(monkeypatch, settings)


def test_each_target_day_keeps_its_capped_intervals_and_input_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import METHOD_SERIES, ForecastSeries, MethodIssue

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    inputs = fake_version(monkeypatch)
    sent = weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    deliver_method_issue(job.pk)
    saved = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert ForecastSeries.values == ["solcast", *(series.value for series in METHOD_SERIES)]
    assert len(inputs) == 2
    assert len(saved) == 3
    for offset, (row, limit) in enumerate(zip(saved, (70, 70, 76), strict=True)):
        assert row.target_date == SLOT.date() + timedelta(days=offset)
        assert (row.version, row.mode, row.status, row.facts_id) == (
            VERSION,
            "paid",
            "issued",
            facts.pk,
        )
        assert row.steps is not None
        assert row.payloads is not None
        assert [step["power_mw"] for step in row.steps] == [0] * 9 + [limit] * 6 + [0] * 9
        assert set(row.payloads) == {"15", "60"}
        for payload in row.payloads.values():
            assert payload["energy_mwh"] == 6 * limit
            assert payload["limit_mw"] == limit
            assert payload["factor"] == 1
            assert set(payload["provenance"]) == {"series", "slot_at", "issued_at", "members"}
        named = row.inputs["target_runs"]
        assert set(named) == {
            run.member.value for call in inputs for run in call.runs if run.day == row.target_date
        }
        assert set(named) == {member.value for member in Member}
        assert named
        for entry in named.values():
            assert entry["sha256"] == HostedRun.objects.get(pk=entry["id"]).sha256
    before = len(sent)
    assert before > 0
    assert len({(query.url.params["models"], query.url.params["run"]) for query in sent}) == before

    deliver_method_issue(job.pk)
    assert len(sent) == before
    assert list(MethodIssue.objects.filter(plant=plant).order_by("target_date")) == saved
    assert len(inputs) == 2


def test_a_change_of_settings_during_the_morning_issue_keeps_every_day_and_wakes_the_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue, Plant

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    at_slot = plant.current_configuration
    assert at_slot is not None

    def change_settings() -> None:
        changed = PlantConfiguration.objects.get(pk=at_slot.pk)
        if Plant.objects.get(pk=plant.pk).current_configuration_id != changed.pk:
            return
        changed.pk = None
        changed.revision += 1
        changed.save()
        Plant.objects.filter(pk=plant.pk).update(
            current_configuration=changed, forecast_updates_dirty_since=None
        )

    fake_version(monkeypatch, before_return=change_settings)

    deliver_method_issue(pending_slot(plant).pk)

    issued = MethodIssue.objects.filter(plant=plant, status="issued")
    assert list(issued.values_list("configuration_id", flat=True)) == [at_slot.pk] * 3
    plant.refresh_from_db()
    assert plant.current_configuration_id != at_slot.pk
    assert plant.forecast_updates_dirty_since == SLOT


def test_method_issuance_writes_60_and_15_minute_payloads_and_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import math

    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    saved = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert len(saved) == 3
    for row in saved:
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        assert row.payloads["60"]["resolution_minutes"] == 60
        assert row.payloads["15"]["resolution_minutes"] == 15
        assert row.payloads["15"]["energy_mwh"] == row.payloads["60"]["energy_mwh"]
        for hour_idx, hourly in enumerate(row.payloads["60"]["intervals"]):
            quarters = row.payloads["15"]["intervals"][4 * hour_idx : 4 * (hour_idx + 1)]
            assert math.fsum(q["energy_mwh"] for q in quarters) == hourly["energy_mwh"]


@pytest.mark.parametrize("binding_timezone", ["Europe/Istanbul", "UTC"])
def test_issued_days_and_outage_scenarios_use_the_region_daylight(
    monkeypatch: pytest.MonkeyPatch, binding_timezone: str
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    system.binding.latitude = 51.5
    system.binding.longitude = 0
    system.binding.timezone = binding_timezone
    system.binding.save(update_fields=("latitude", "longitude", "timezone"))
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid stopped",
        notes="",
        starts_at=SLOT - timedelta(hours=1),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)

    rows = list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))
    assert [(row.target_date, row.status) for row in rows] == [
        (SLOT.date() + timedelta(days=offset), "issued") for offset in range(3)
    ]
    for row in rows:
        start, end = local_day_bounds(row.target_date, system.region.timezone)
        daylight = daylight_window(
            row.target_date, system.region.timezone, system.region.latitude, system.region.longitude
        )
        assert daylight.sunrise is not None
        assert daylight.sunset is not None
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        windows = [
            {"start": start.isoformat(), "end": end.isoformat()} for start, end in daylight.windows
        ]
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        for resolution in ("15", "60"):
            scenario = row.outage_scenarios[resolution]
            assert scenario["status"] == "estimated"
            for result in (row.payloads[resolution], scenario["result"]):
                assert result["resolution_minutes"] == int(resolution)
                assert result["start"] == start.isoformat()
                assert result["end"] == end.isoformat()
                assert result["complete"] is True
                assert result["daylight"]["sunrise"] == daylight.sunrise.isoformat()
                assert result["daylight"]["sunset"] == daylight.sunset.isoformat()
                assert result["daylight"]["status"] == daylight.status
                assert result["daylight"]["windows"] == windows


@pytest.mark.parametrize(
    ("effect", "status"),
    [("unknown", "unknown_impact"), ("plant_stopped", "estimated")],
    ids=["unknown", "stop"],
)
def test_issued_and_replayed_training_keep_hours_under_an_outage_of_unknown_capacity(
    monkeypatch: pytest.MonkeyPatch, effect: str, status: str
) -> None:
    from pyracast.method_forecasts.assemble import slot_day
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    weather_transport(monkeypatch)
    zone = system.region.timezone
    day = slot_day(SLOT, zone)
    start, _ = local_day_bounds(day - timedelta(days=2), zone)
    end, _ = local_day_bounds(day, zone)
    hour = timedelta(hours=1)
    seeded = tuple(
        MeterHour(start + offset * hour, 26.0) for offset in range((end - start) // hour)
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=row.start,
            ends_at=row.start + hour,
            energy_mwh=row.energy_mwh,
            quality="valid",
            source="Plant meter",
            recorded_by=system.member,
        )
        for row in seeded
    )
    incident = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start,
        ends_at=None,
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)

    rows = list(MethodIssue.objects.filter(plant=plant))
    assert [row.status for row in rows] == ["issued"] * 3
    for row in rows:
        assert row.outage_scenarios is not None
        scenario = row.outage_scenarios["60"]
        assert scenario["status"] == status
        assert ("unknown_outage_impact" in scenario["result"]["quality_flags"]) is (
            effect == "unknown"
        )
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=1))
    save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        kind=incident.kind,
        title=incident.title,
        notes=incident.notes,
        starts_at=incident.starts_at,
        ends_at=incident.ends_at,
        effect="plant_stopped" if effect == "unknown" else "unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    output = StringIO()
    call_command(
        "forecast_method_status",
        username=system.admin.username,
        plant_id=plant.pk,
        export_inputs=SLOT,
        stdout=output,
    )
    assert json.loads(output.getvalue())["digests_equal"] is True
    assert {row.inputs["meter_sha256"] for row in rows} == {
        meter_digest(seeded if effect == "unknown" else ())
    }


@pytest.mark.parametrize("answer_kind", ["refused", "incomplete"])
def test_an_unusable_gate_run_uses_the_held_previous_cycle(
    monkeypatch: pytest.MonkeyPatch, answer_kind: str
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    inputs = fake_version(monkeypatch)
    gate = datetime(2026, 11, 28, tzinfo=UTC)

    def answer(request: httpx.Request) -> httpx.Response:
        if (
            request.url.params["models"] == "icon_global"
            and request.url.params["run"] == "2026-11-28T00:00"
        ):
            if answer_kind == "refused":
                return httpx.Response(400, json={"error": True, "reason": "Run unavailable"})
            response = recorded_history(request).json()
            response["hourly"]["direct_normal_irradiance"][33] = None
            return httpx.Response(200, json=response)
        return recorded_history(request)

    hold_run(Member.ICON_GLOBAL, gate - timedelta(days=1), SLOT - timedelta(days=1))
    end = SLOT + timedelta(minutes=15)
    sent = weather_transport(monkeypatch, answer)
    monkeypatch.setattr(timezone, "now", lambda: end)
    job = pending_slot(plant)
    job.available_at = end
    job.save(update_fields=("available_at",))
    deliver_method_issue(job.pk)

    requests = [(request.url.params["models"], request.url.params["run"]) for request in sent]
    assert ("icon_global", "2026-11-27T00:00") not in requests
    if answer_kind == "refused":
        assert len(requests) == 5
        assert requests[-1] == ("icon_global", "2026-11-27T18:00")
    else:
        assert len(requests) == 4
    day_ahead = [
        run
        for run in inputs[0].runs
        if run.member == "icon_global" and run.day == SLOT.date() + timedelta(days=1)
    ]
    assert [run.initialised_at for run in day_ahead] == [gate - timedelta(days=1)]


@pytest.mark.usefixtures("paid_road_only")
def test_provider_unavailability_records_misses_then_computes_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodCheck
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    inputs = fake_version(monkeypatch, status="too_few_members")
    sent = weather_transport(
        monkeypatch, lambda _: httpx.Response(503, headers={"Retry-After": "120"})
    )
    job = pending_slot(plant)
    checks = window_checks(SLOT)
    for index, check in enumerate(checks):
        monkeypatch.setattr(timezone, "now", lambda check=check: check)
        deliver_method_issue(job.pk)
        job.refresh_from_db()
        assert job.attempts == 0
        assert len(sent) == index + 1
        if check < checks[-1]:
            assert job.available_at == checks[index + 1]
            assert not MethodIssue.objects.filter(plant=plant).exists()
            assert not inputs
    assert len(inputs) == 2
    assert (
        list(MethodIssue.objects.values_list("status", "payloads"))
        == [("too_few_members", None)] * 3
    )
    assert MethodCheck.objects.filter(job=job).count() == len(checks)


@pytest.mark.parametrize(
    "status",
    ["too_few_members", "short_meter_history", "short_analog_history", "missing_hours"],
)
def test_an_unissued_day_records_its_reason_at_the_end_of_the_window(
    monkeypatch: pytest.MonkeyPatch, status: DayStatus
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    weather_transport(monkeypatch)
    fake_version(monkeypatch, status=status)
    job = pending_slot(plant)
    checks = window_checks(SLOT)
    for check in checks:
        monkeypatch.setattr(timezone, "now", lambda check=check: check)
        deliver_method_issue(job.pk)
        if check < checks[-1]:
            assert not MethodIssue.objects.filter(plant=plant).exists()
    assert (
        list(
            MethodIssue.objects.filter(plant=plant).values_list(
                "status", "payloads", "outage_scenarios", "steps"
            )
        )
        == [(status, None, None, None)] * 3
    )


@pytest.mark.parametrize(("at", "requests"), [(39.0, 1), (40.0, 0)])
def test_a_check_reserves_compute_time_and_the_next_check_reuses_its_stored_runs(
    monkeypatch: pytest.MonkeyPatch, at: float, requests: int
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    calls = fake_version(monkeypatch)
    elapsed = at

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        elapsed += 50.0
        return weather(request)

    sent = weather_transport(monkeypatch, provider)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    monotonic_reads = 0

    def monotonic() -> float:
        nonlocal monotonic_reads
        monotonic_reads += 1
        return 0.0 if monotonic_reads == 1 else elapsed

    deliver_method_issue(job.pk, monotonic=monotonic)
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "")
    assert job.available_at == window_checks(SLOT)[1]
    assert not calls
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert len(sent) == requests
    starts = {(query.url.params["models"], query.url.params["run"]) for query in sent}
    sent.clear()
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    deliver_method_issue(job.pk, monotonic=lambda: 0.0)
    assert starts.isdisjoint(
        (query.url.params["models"], query.url.params["run"]) for query in sent
    )
    assert len(sent) == len(Member) - requests
    assert len(calls) == 2


@pytest.mark.parametrize("mode", ["free", "paid"])
def test_local_issues_name_their_provider_mode_and_keep_the_key_private(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    caplog: pytest.LogCaptureFixture,
    mode: Literal["free", "paid"],
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    sent = weather_transport(monkeypatch)
    key = provider_key("WEATHER")
    settings.PYRACAST_OPENMETEO_API_KEY = key if mode == "paid" else ""
    caplog.set_level("DEBUG")
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    assert sent
    assert {query.url.params.get("apikey") for query in sent} == (
        {key} if mode == "paid" else {None}
    )
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        stdout=output,
    )
    assert key not in output.getvalue()
    assert all(key not in repr(record.__dict__) for record in caplog.records)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT row_to_json(t)::text FROM plants_plantmethodfacts t UNION ALL "
            "SELECT row_to_json(t)::text FROM plants_methodissue t UNION ALL "
            "SELECT row_to_json(t)::text FROM method_forecasts_methodslotjob t UNION ALL "
            "SELECT row_to_json(t)::text FROM hosted_weather_hostedrun t"
        )
        assert all(key not in body for (body,) in cursor.fetchall())
        cursor.execute("SELECT DISTINCT mode FROM plants_methodissue")
        assert cursor.fetchall() == [(mode,)]
        cursor.execute("SELECT DISTINCT origin FROM plants_methodissue")
        assert cursor.fetchall() == [("live",)]


@pytest.mark.parametrize(
    ("field", "value", "constraint"),
    [
        ("status", "issued", "methodissue_payload_chk"),
        ("status", "unknown", "methodissue_status_chk"),
        ("mode", "test", "methodissue_mode_chk"),
        ("version", "other", "methodissue_version_chk"),
    ],
)
def test_issue_rows_refuse_invalid_status_mode_version_or_missing_payloads(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str, constraint: str
) -> None:
    from django.db import IntegrityError, transaction

    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    row: dict[str, int | date | str | None] = {
        "plant_id": plant.pk,
        "configuration_id": plant.current_configuration_id,
        "capacity_id": capacity_of(plant).pk,
        "facts_id": facts.pk,
        "version": VERSION,
        "slot_at": SLOT,
        "reference_at": SLOT,
        "target_date": SLOT.date() + timedelta(days=1),
        "cutoff_at": SLOT + timedelta(days=1),
        "issued_at": SLOT,
        "mode": "paid",
        "origin": "live",
        "status": "too_few_members",
    }
    accepted_day = SLOT.date() + timedelta(days=2)
    insert = (
        "INSERT INTO plants_methodissue "
        "(plant_id, configuration_id, capacity_id, facts_id, version, slot_at, reference_at, "
        "target_date, cutoff_at, issued_at, mode, origin, status, inputs, diagnostics) "
        "VALUES (%(plant_id)s, %(configuration_id)s, %(capacity_id)s, %(facts_id)s, %(version)s, "
        "%(slot_at)s, %(reference_at)s, %(target_date)s, %(cutoff_at)s, %(issued_at)s, "
        "%(mode)s, %(origin)s, %(status)s, '{}', '{}')"
    )
    with connection.cursor() as cursor:
        cursor.execute(insert, row | {"target_date": accepted_day})
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(insert, row | {field: value})
    assert violated_constraint(error.value) == constraint
    assert list(MethodIssue.objects.filter(plant=plant).values_list("target_date", flat=True)) == [
        accepted_day
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "no_configuration",
        "unsupported_mounting",
        "facts_incomplete",
        "method_error",
        "attempts_exhausted",
    ],
)
def test_a_slot_failure_saves_the_reason_for_every_target_day(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from dataclasses import replace
    from decimal import Decimal

    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.capacity import (
        CapacityArray,
        capacity_rows,
        latest_capacity,
        record_capacity,
    )
    from pyracast.plants.models import (
        ArrayPlacement,
        CapacityOrigin,
        MethodIssue,
        MountKind,
        PlantCapacity,
        PlantCapacityArray,
        PlantCapacityRow,
        PlantCapacityStation,
        ThermalClass,
    )
    from tests.support.method_issues import enrol_capacity

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    assert plant.current_configuration_id is not None
    configuration = PlantConfiguration.objects.filter(pk=plant.current_configuration_id)
    if failure == "no_configuration":
        configuration.update(created_at=SLOT + timedelta(seconds=1))
    elif failure == "unsupported_mounting":
        latest = latest_capacity(plant.pk)
        assert latest is not None
        dual = CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.GROUND,
            mount=MountKind.DUAL_AXIS,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.FREESTANDING,
        )
        record_capacity(
            plant,
            tuple(replace(row, arrays=(dual,)) for row in capacity_rows(latest)),
            actor=latest.actor,
            origin=CapacityOrigin.SYSTEM,
            revision=latest.revision + 1,
            recorded_at=latest.recorded_at,
        )
    elif failure == "facts_incomplete":
        PlantCapacityArray.objects.filter(row__capacity__plant=plant).delete()
        PlantCapacityStation.objects.filter(row__capacity__plant=plant).delete()
        PlantCapacityRow.objects.filter(capacity__plant=plant).delete()
        PlantCapacity.objects.filter(plant=plant).delete()
        enrol_capacity(plant, system.admin, SLOT + timedelta(seconds=1))

    def break_method() -> None:
        if failure == "method_error":
            raise ArithmeticError("Private calculation details")

    calls = fake_version(monkeypatch, before_return=break_method)
    if failure == "attempts_exhausted":
        from pyracast.method_forecasts.gate import gate_run

        for member in Member:
            hold_run(member, gate_run(member, SLOT), SLOT)
        for expected_attempt in range(1, 6):
            monkeypatch.setattr(timezone, "now", lambda moment=job.available_at: moment)
            clock = iter((0.0,))

            def monotonic(clock: Iterator[float] = clock) -> float:
                return next(clock, 101.0)

            deliver_method_issue(job.pk, monotonic=monotonic)
            job.refresh_from_db()
            if expected_attempt < 5:
                assert (job.status, job.attempts) == ("retry", expected_attempt)
                assert not MethodIssue.objects.filter(plant=plant).exists()
        assert (job.status, job.phase, job.attempts) == ("retry", "catch_up", 0)
    else:
        if failure == "method_error":
            job.attempts = 4
            job.save(update_fields=("attempts",))
        deliver_method_issue(job.pk)
    rows = MethodIssue.objects.filter(plant=plant).values_list(
        "status", "payloads", "outage_scenarios", "steps"
    )
    if failure == "facts_incomplete":
        job.refresh_from_db()
        assert (job.status, job.last_error) == ("failed", "facts_incomplete")
        assert not rows
    else:
        assert list(rows) == [(failure, None, None, None)] * 3
    assert [inputs.target_days for inputs in calls] == (
        [(SLOT.date() + timedelta(days=1), SLOT.date() + timedelta(days=2))]
        if failure == "method_error"
        else []
    )


@pytest.mark.parametrize(
    ("point", "issued"),
    [((39.5, 35.5), False), ((39.004, 34.996), False), ((39, 35), True)],
    ids=["other_cell", "same_cell", "unchanged"],
)
def test_a_moved_plant_issues_only_with_an_altitude_recorded_at_its_site(
    monkeypatch: pytest.MonkeyPatch, point: tuple[float, float], issued: bool
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue
    from pyracast.regions.models import Region

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    latitude, longitude = point
    Region.objects.filter(pk=system.region.pk).update(latitude=latitude, longitude=longitude)
    type(system.binding).objects.filter(pk=system.binding.pk).update(
        latitude=latitude, longitude=longitude
    )
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        latitude=latitude, longitude=longitude
    )
    calls = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    deliver_method_issue(job.pk)

    statuses = list(MethodIssue.objects.filter(plant=plant).values_list("status", flat=True))
    job.refresh_from_db()
    if issued:
        assert statuses == ["issued"] * 3
        assert calls
    else:
        assert statuses == []
        assert (job.status, job.last_error) == ("stale", "region_changed")
        assert calls == []


def test_local_calibration_leaves_the_versioned_forecast_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue
    from tests.support.console_records import meter_and_calibration

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    weather_transport(monkeypatch)
    inputs = fake_version(monkeypatch)
    _, calibration = meter_and_calibration(system, plant)
    assert calibration.factor == 0.5
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    def outcome() -> list[dict[str, object]]:
        return [
            dict(row)
            for row in MethodIssue.objects.filter(plant=plant)
            .order_by("target_date")
            .values(
                "configuration_id",
                "facts_id",
                "version",
                "slot_at",
                "target_date",
                "cutoff_at",
                "issued_at",
                "mode",
                "status",
                "payloads",
                "outage_scenarios",
                "steps",
                "inputs",
            )
        ]

    from pyracast.method_forecasts.gate import gate_run

    for member in Member:
        hold_run(member, gate_run(member, SLOT), SLOT)
    collect_point(SLOT, SLOT)
    with transaction.atomic():
        deliver_method_issue(job.pk)
        calibrated = outcome()
        assert len(calibrated) == 3
        transaction.set_rollback(True)
    from pyracast.plants.models import CalibrationActivation

    CalibrationActivation.objects.filter(calibration=calibration).delete()
    deliver_method_issue(job.pk)
    second = outcome()
    assert inputs[:2] == inputs[2:]
    for first, last in zip(calibrated, second, strict=True):
        first.pop("inputs")
        last.pop("inputs")
        assert first == last


@pytest.mark.parametrize("kind", ["wrong_version", "partial_hours"])
def test_an_invalid_method_result_becomes_a_failure_for_every_target_day(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    calls = fake_version(monkeypatch)
    original = issue.forecast
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    def broken(version: str, inputs: MethodInput) -> MethodOutput:
        output = original(version, inputs)
        if kind == "wrong_version":
            return replace(output, version="wrong")
        return replace(
            output, days=tuple(replace(day, hours=day.hours[:-1]) for day in output.days)
        )

    monkeypatch.setattr(issue, "forecast", broken)
    job = pending_slot(plant)
    job.attempts = 4
    job.save(update_fields=("attempts",))
    deliver_method_issue(job.pk)
    assert list(MethodIssue.objects.values_list("status", "payloads")) == [
        ("method_error", None),
        ("method_error", None),
        ("method_error", None),
    ]
    assert len(calls) == 1


def test_production_without_provider_access_exhausts_the_slot_without_free_requests(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    sent = weather_transport(monkeypatch)
    settings.DEBUG = False
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("retry", "paid_mode_required")
    job.attempts = 4
    job.save(update_fields=("attempts",))
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    deliver_method_issue(job.pk)

    assert not sent
    assert list(MethodIssue.objects.values_list("status", "mode")) == [
        ("attempts_exhausted", "paid"),
        ("attempts_exhausted", "paid"),
        ("attempts_exhausted", "paid"),
    ]


def test_an_unqualified_zone_is_not_claimed_or_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    sent = weather_transport(monkeypatch)
    system.region.timezone = system.binding.timezone = "Asia/Kathmandu"
    system.region.save(update_fields=("timezone",))
    system.binding.save(update_fields=("timezone",))
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    assert not sent
    assert not MethodIssue.objects.exists()


def test_a_polar_night_failure_uses_local_midnight_as_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    system.region.latitude = system.binding.latitude = 89
    system.region.save(update_fields=("latitude",))
    system.binding.save(update_fields=("latitude",))
    enroll(system, plant, monkeypatch)
    fake_version(monkeypatch)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        created_at=SLOT + timedelta(seconds=1)
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    first = datetime(2026, 11, 28, 21, tzinfo=UTC)
    assert list(
        MethodIssue.objects.order_by("target_date").values_list("cutoff_at", flat=True)
    ) == [first - timedelta(days=1), first, first + timedelta(days=1)]
