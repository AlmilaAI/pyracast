import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue, weather_history_reconcile
from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS
from pyracast.method_forecasts.inputs import recorded_inputs_match
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.openmeteo.series import Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
)
from tests.support.delivery_health import answering_broker
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.morning_history import (
    AFTER,
    CATCH_UP,
    DAY,
    HOUR,
    REFERENCE,
    START,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)
from tests.support.weather_accounts import seed_services

pytestmark = pytest.mark.django_db(transaction=True)


def _mark_healthy_dispatcher(now: datetime) -> None:
    for phase in DispatcherPhase:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={
                "attempted_at": now,
                "succeeded_at": now,
                "last_error": "",
                "duration_ms": 1,
                "published": 0,
            },
        )


@pytest.mark.parametrize(
    "meter_days",
    [0, 5],
    ids=["zero_meter", "five_days_meter"],
)
def test_short_meter_history_adds_no_weather_requests_across_schedule_reclaim_and_late_claim(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    meter_days: int,
) -> None:
    received = solar_transport(monkeypatch, settings)
    answering_broker(monkeypatch)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = make_tracker_site(label=f"short-{meter_days}")
    seed_weather_history(39.0, 35.0, START, TODAY - DAY)
    assert (
        WeatherFeed.objects.update(
            entry_complete_at=now, entry_remaining_items=0, recent_entry_complete_at=now
        )
        == 1
    )
    if meter_days:
        seed_meter_days(plant, member, TODAY - timedelta(days=meter_days), TODAY - DAY)

    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert len(received) == 4
    assert job.status == SlotStatus.RETRY
    assert job.available_at == WINDOW[1]

    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.RETRY,
        last_error="transient",
        attempts=1,
        available_at=WINDOW[0] + timedelta(minutes=1),
    )
    now = WINDOW[0] + timedelta(minutes=1) + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert len(received) == 4
    assert job.status == SlotStatus.RETRY

    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.RUNNING,
        available_at=WINDOW[0] + timedelta(minutes=1),
        lease_token=uuid.uuid4(),
        lease_expires_at=WINDOW[0] + timedelta(minutes=2) - timedelta(seconds=1),
    )
    now = WINDOW[0] + timedelta(minutes=2) + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert len(received) == 4
    assert job.status == SlotStatus.RETRY

    # Finish the rest of the ordinary schedule (window end writes refusal rows, catch-ups re-check).
    while job.status == SlotStatus.RETRY:
        now = job.available_at + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()

    deliver_method_issue(job.pk)
    assert len(received) == 4
    assert (job.status, job.attempts) == (SlotStatus.SUCCEEDED, 0)

    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert [row.target_date for row in rows] == [TODAY, TOMORROW, AFTER]
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in rows)
    assert all(row.version == "open-blend-v7" for row in rows)
    coverage = rows[-1].diagnostics.get("history_coverage")
    assert coverage is not None
    assert coverage["stage"] == MethodIssueStatus.SHORT_METER_HISTORY
    assert coverage["member_meter_counts"] == [[meter_days, meter_days * 11]] * len(Member)
    from django.test import Client

    from pyracast.accounts.models import UserLanguagePreference
    from tests.support.api import verified_admin

    client = Client()
    client.force_login(member)
    base = f"/api/tenants/{plant.region.tenant_id}"
    reasons = client.get(f"{base}/sites/").json()["results"][0]["plant"]["parameters"][
        "forecast_reasons"
    ]
    if meter_days:
        assert reasons[0]["progress"] == {
            "basis": "preliminary",
            "meter_days": meter_days,
            "required_meter_days": 7,
        }
        console, operator = verified_admin()
        for language, text in (
            ("en", "preliminary check, as of 10 December"),
            ("tr", "ön kontrol, 10 Aral\u0131k itibar\u0131yla"),
        ):
            UserLanguagePreference.objects.update_or_create(
                user=operator, defaults={"language": language}
            )
            listing = console.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
            assert text in listing
    else:
        assert reasons[0]["code"] == "no_production_data"
    for day in (TODAY - DAY, TODAY, TOMORROW, AFTER):
        data = client.get(
            f"{base}/regions/{plant.region_id}/plants/{plant.pk}/forecast/",
            {"date": day.isoformat()},
        ).json()
        assert data["forecast_reasons"] == (reasons if day >= TODAY else [])
    assert len(received) == 4
    checks = list(MethodCheck.objects.filter(job=job).order_by("check_at"))
    assert len(checks) == len(WINDOW) + len(CATCH_UP)
    assert all(check.runs == [] for check in checks)

    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1

    # Separate plant claimed late after 09:25 UTC: writes TOMORROW & AFTER only (no TODAY).
    now = REFERENCE - HOUR
    late_member, _, _, _, late_plant = make_tracker_site(
        label=f"late-{meter_days}", latitude=38.0, longitude=34.0
    )
    seed_weather_history(38.0, 34.0, START, TODAY - DAY)
    if meter_days:
        seed_meter_days(late_plant, late_member, TODAY - timedelta(days=meter_days), TODAY - DAY)
    late_at = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
    late_job = run_morning_schedule(late_plant, monkeypatch, start=late_at)
    assert len(received) == 8
    assert (late_job.status, late_job.attempts) == (SlotStatus.SUCCEEDED, 0)
    late_rows = list(MethodIssue.objects.filter(plant=late_plant).order_by("target_date"))
    assert [row.target_date for row in late_rows] == [TOMORROW, AFTER]
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in late_rows)


def test_catch_up_issues_from_held_gates_when_remaining_weather_history_arrives_at_08_00(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = make_tracker_site(label="catchup-cross")
    seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
    # Only five days of weather are held at 05:40 UTC.
    seed_weather_history(39.0, 35.0, TODAY - timedelta(days=5), TODAY - DAY)

    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)

    for moment in (*WINDOW, *CATCH_UP[:-2]):
        now = moment + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()
        assert len(received) == 4
        assert job.status == SlotStatus.RETRY

    refusals = list(
        MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date")
    )
    assert len(refusals) == 3
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in refusals)
    assert job.available_at == CATCH_UP[-2]  # 08:25 UTC

    # Remaining historical weather arrives at 08:00 UTC.
    arrival = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    seed_weather_history(
        39.0, 35.0, date(2026, 9, 20), TODAY - timedelta(days=6), fetched_at=arrival
    )

    now = CATCH_UP[-2] + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert len(received) == 4
    assert (job.status, job.attempts) == (SlotStatus.SUCCEEDED, 0)
    issued = list(
        MethodIssue.objects.filter(plant=plant, slot_at=CATCH_UP[-2]).order_by("target_date")
    )
    assert [row.target_date for row in issued] == [TODAY, TOMORROW, AFTER]
    assert all(row.status == MethodIssueStatus.ISSUED for row in issued)
    assert all(
        {"history_coverage", "history_progress"}.isdisjoint(row.diagnostics) for row in issued
    )
    assert all(row.version == "open-blend-v7" for row in issued)


@pytest.mark.parametrize(
    "case",
    [
        "full_stop_outage_leaves_five_days",
        "history_from_leaves_five_days",
        "five_days_held_weather",
        "single_member_held_weather",
    ],
)
def test_filtered_meter_or_short_held_weather_adds_no_requests(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    case: str,
) -> None:
    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    history_from = TODAY - timedelta(days=5) if case == "history_from_leaves_five_days" else START
    member, _, tenant, region, plant = make_tracker_site(label=case[:20], history_from=history_from)

    if case == "full_stop_outage_leaves_five_days":
        seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY)
        outage_start, _ = local_day_bounds(date(2026, 9, 20), region.timezone)
        _, outage_end = local_day_bounds(TODAY - timedelta(days=6), region.timezone)
        save_incident(
            WorkspaceMember(member),
            tenant.pk,
            region.pk,
            plant.pk,
            kind="grid",
            title="Long plant stop",
            notes="",
            starts_at=outage_start,
            ends_at=outage_end,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
    elif case == "history_from_leaves_five_days":
        seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY)
    elif case == "five_days_held_weather":
        seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        seed_weather_history(39.0, 35.0, TODAY - timedelta(days=5), TODAY - DAY)
    elif case == "single_member_held_weather":
        seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        seed_weather_history(
            39.0, 35.0, date(2026, 9, 20), TODAY - DAY, models=(Model.ICON_GLOBAL,)
        )

    job = run_morning_schedule(plant, monkeypatch)
    assert len(received) == 4
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert len(rows) == 3
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in rows)


def test_horizon_boundary_fetches_when_later_target_day_reaches_threshold(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = make_tracker_site(label="horizon-edge")
    # Six counted days up to the day before yesterday for today, seven for tomorrow.
    first = TODAY - timedelta(days=7)
    seed_meter_days(plant, member, first, TODAY - DAY)
    seed_weather_history(39.0, 35.0, first, TODAY - DAY)

    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(job.pk)

    assert len(received) == 4
    rows = MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date")
    assert [(row.target_date, row.status) for row in rows] == [
        (TOMORROW, MethodIssueStatus.ISSUED),
        (AFTER, MethodIssueStatus.ISSUED),
    ]


@pytest.mark.parametrize("load_state", ["none", "queued", "stopped"])
def test_system_enrolled_plant_matches_person_enrolled_twin_and_shares_cell_runs(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, load_state: str
) -> None:
    received = solar_transport(monkeypatch, settings)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )

    enroll_at = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    now = enroll_at
    monkeypatch.setattr(timezone, "now", lambda: now)

    # Person-enrolled twin at cell A (39.0, 35.0).
    p_member, _, _, _, person_plant = make_tracker_site(
        label=f"person-{load_state}",
        latitude=39.0,
        longitude=35.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=True,
    )
    seed_meter_days(person_plant, p_member, date(2026, 9, 20), TODAY - DAY)
    seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY, fetched_at=enroll_at - HOUR)

    # System-enrolled twin at distinct cell B (38.0, 34.0) with identical weather/meter/elevation.
    s_member, _, _, _s_region, sys_plant = make_tracker_site(
        label=f"system-{load_state}",
        latitude=38.0,
        longitude=34.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=False,
    )
    seed_meter_days(sys_plant, s_member, date(2026, 9, 20), TODAY - DAY)
    seed_weather_history(38.0, 34.0, date(2026, 9, 20), TODAY - DAY, fetched_at=enroll_at - HOUR)

    # Second system-enrolled plant sharing cell B (38.0, 34.0).
    s2_member, _, _, _, sys_peer = make_tracker_site(
        label=f"peer-{load_state}",
        latitude=38.0,
        longitude=34.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=False,
    )
    seed_meter_days(sys_peer, s2_member, date(2026, 9, 20), TODAY - DAY)

    if load_state == "none":
        WeatherFeed.objects.all().delete()
    else:
        from tests.support.weather_loads import weather_feed

        weather_feed(sys_plant, "active" if load_state == "queued" else "stopped")

    actors = register_actors(StubBroker())
    dict(phases(actors, enroll_at))["reconcile"]()
    assert PlantMethodFacts.objects.get(plant=sys_plant, revision=1).origin == "system"
    assert PlantMethodFacts.objects.get(plant=sys_peer, revision=1).origin == "system"

    now = REFERENCE + TICK
    dict(phases(actors, now))["method"]()

    person_job = MethodSlotJob.objects.get(plant=person_plant, slot_at=REFERENCE)
    sys_job = MethodSlotJob.objects.get(plant=sys_plant, slot_at=REFERENCE)
    peer_job = MethodSlotJob.objects.get(plant=sys_peer, slot_at=REFERENCE)

    deliver_method_issue(person_job.pk)
    person_reqs = [
        (r.url.params["models"], r.url.params.get("run"), r.url.params.get("forecast_hours"))
        for r in received
    ]
    received.clear()

    deliver_method_issue(sys_job.pk)
    sys_reqs = [
        (r.url.params["models"], r.url.params.get("run"), r.url.params.get("forecast_hours"))
        for r in received
    ]
    assert sys_reqs == person_reqs
    assert len(sys_reqs) == 4
    received.clear()

    # Peer plant in the same cell reuses stored target runs with 0 extra HTTP requests.
    deliver_method_issue(peer_job.pk)
    assert received == []

    for plant in (person_plant, sys_plant, sys_peer):
        rows = list(
            MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date")
        )
        assert [row.status for row in rows] == [MethodIssueStatus.ISSUED] * 3
        assert all(row.version == "open-blend-v7" for row in rows)


def _seed_live_shaped_tracker(label: str, *, latitude: float, longitude: float) -> Plant:
    member, _, tenant, region, plant = make_tracker_site(
        label=label, latitude=latitude, longitude=longitude, enroll_person=True
    )
    seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY, use_half_hour_pairs=True)
    seed_weather_history(latitude, longitude, date(2026, 9, 20), TODAY - DAY)
    outage_start, _ = local_day_bounds(TODAY - 5 * DAY, region.timezone)
    outage_end, _ = local_day_bounds(TODAY, region.timezone)
    save_incident(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        plant.pk,
        kind="panels",
        title="One block reduced",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    return plant


def _request_signature(request: httpx.Request) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    return (
        request.method,
        request.url.host,
        request.url.path,
        tuple(
            sorted(
                (key, value) for key, value in request.url.params.multi_items() if key != "apikey"
            )
        ),
    )


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    if isinstance(normalized.get("configuration"), dict):
        normalized["configuration"] = {
            key: value for key, value in normalized["configuration"].items() if key != "id"
        }
    if isinstance(normalized.get("provenance"), dict):
        normalized["provenance"] = {
            key: (
                len(value) if key == "incident_revision_ids" and isinstance(value, list) else value
            )
            for key, value in normalized["provenance"].items()
        }
    return normalized


def _normalize_scenario(scenario: dict[str, Any] | None) -> dict[str, Any] | None:
    if scenario is None:
        return None
    return {
        "evaluated_at": scenario["evaluated_at"],
        "status": scenario["status"],
        "incident_revision_count": len(scenario["incident_revision_ids"]),
        "incidents": [
            {
                key: value
                for key, value in incident.items()
                if key not in ("id", "incident_id", "revision_id")
            }
            for incident in scenario["incidents"]
        ],
        "result": _normalize_payload(scenario["result"]),
    }


def _issue_snapshot(plant: Plant) -> list[dict[str, Any]]:
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    return [
        {
            "target_date": row.target_date,
            "version": row.version,
            "status": row.status,
            "mode": row.mode,
            "origin": row.origin,
            "slot_at": row.slot_at,
            "reference_at": row.reference_at,
            "cutoff_at": row.cutoff_at,
            "payloads": (
                None
                if row.payloads is None
                else {res: _normalize_payload(body) for res, body in row.payloads.items()}
            ),
            "steps": row.steps,
            "stages": row.stages,
            "outage_scenarios": (
                None
                if row.outage_scenarios is None
                else {res: _normalize_scenario(body) for res, body in row.outage_scenarios.items()}
            ),
            "inputs": {
                key: (
                    len(value)
                    if key in ("weather_ids", "meter_snapshot_ids", "incident_revision_ids")
                    and isinstance(value, list)
                    else {
                        member: {k: v for k, v in meta.items() if k != "id"}
                        for member, meta in value.items()
                    }
                    if key == "target_runs" and isinstance(value, dict)
                    else value
                )
                for key, value in row.inputs.items()
            },
            "diagnostics": {
                key: value
                for key, value in row.diagnostics.items()
                if key not in ("compute_seconds", "past")
            },
        }
        for row in rows
    ]


def test_live_shaped_tracker_requests_and_issues_stay_identical(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = _seed_live_shaped_tracker("live-shape", latitude=39.0, longitude=35.0)

    job = run_morning_schedule(plant, monkeypatch)
    assert len(received) == 4
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert [(row.target_date, row.version, row.status) for row in rows] == [
        (TODAY, "open-blend-v7", MethodIssueStatus.ISSUED),
        (TOMORROW, "open-blend-v7", MethodIssueStatus.ISSUED),
        (AFTER, "open-blend-v7", MethodIssueStatus.ISSUED),
    ]
    for row in rows:
        prepared = prepare_recorded_issue(row)
        assert recorded_inputs_match(row, prepared)
        assert any(fact.dc_mw == 60.0 for fact in prepared.inputs.plant.facts_by_date)
        assert set(row.inputs["target_runs"]) == {member.value for member in Member}


def test_live_shaped_tracker_matches_zero_threshold_bypass(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:

    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    guarded = _seed_live_shaped_tracker("live-guarded", latitude=39.0, longitude=35.0)

    real_thresholds = issue.HISTORY_THRESHOLDS
    assert real_thresholds.min_meter_days > 0

    run_morning_schedule(guarded, monkeypatch)
    guarded_reqs = [_request_signature(request) for request in received]
    guarded_snapshot = _issue_snapshot(guarded)
    assert len(guarded_reqs) == 4
    received.clear()

    call_command("flush", verbosity=0, interactive=False)
    seed_services()
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    bypassed = _seed_live_shaped_tracker("live-bypassed", latitude=39.0, longitude=35.0)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    run_morning_schedule(bypassed, monkeypatch)
    bypassed_reqs = [_request_signature(request) for request in received]
    bypassed_snapshot = _issue_snapshot(bypassed)

    assert guarded_reqs == bypassed_reqs
    assert guarded_snapshot == bypassed_snapshot


def test_live_shaped_tracker_refuses_when_threshold_exceeds_history(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = solar_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = _seed_live_shaped_tracker("live-forced-refusal", latitude=39.0, longitude=35.0)

    monkeypatch.setattr(
        issue,
        "HISTORY_THRESHOLDS",
        replace(issue.HISTORY_THRESHOLDS, min_meter_days=10_000),
    )
    job = run_morning_schedule(plant, monkeypatch)
    assert len(received) == 4
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert len(rows) == 3
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in rows)
