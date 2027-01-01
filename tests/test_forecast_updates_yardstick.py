from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    DayStatus,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.models import (
    HostedRun,
    MorningOpportunity,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherUsage,
)
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.stop_judgement_runtime import deliver_stop_judgement
from pyracast.method_forecasts.weather_history_state import point_fields
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import MethodIssue, MethodIssueVersion
from pyracast.plants.stop_checks import readings_arrived
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    ReplayPlant,
    without_reconcile_time_budget,
)
from tests.support.meter_periods import meter_source
from tests.support.method_issues import (
    FACTS,
    LIVE_SLOT,
    VERSION,
    count_stations,
    enroll,
    neutral_plant,
    recorded_access,
    sample_stages,
    weather_transport,
)
from tests.support.satellite import answer_satellite_requests, satellite_provider, steady

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"
_FORBIDDEN_PROVIDER_ACTORS = frozenset(
    {
        "collect_morning_weather",
        "deliver_weather_feed",
        "deliver_collection",
        "deliver_epias_job",
        "deliver_meter_acquisition",
        "refresh_market_directory",
    }
)


def _capacity_and_meter_method(
    calls: list[MethodInput] | None = None,
) -> Callable[[MethodInput], MethodOutput]:
    """Deterministic method using dated DC capacity and lagged meter history (lag=2 days),
    mirroring open_blend's METER_LAG_DAYS masking so partial losses and training changes both
    move outputs while target-day meter readings never affect outputs."""

    def run(inputs: MethodInput) -> MethodOutput:
        if calls is not None:
            calls.append(inputs)
        days: list[DayForecast] = []
        for target in inputs.target_days:
            used = tuple(
                member
                for member in Member
                if any(r.member == member and r.day == target for r in inputs.runs)
            )
            status: DayStatus = "issued" if len(used) >= 2 else "too_few_members"
            if status != "issued":
                days.append(
                    DayForecast(
                        target,
                        status,
                        used,
                        (),
                        DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 0, 0, 0),
                        stages=None,
                    )
                )
                continue
            max_meter_day = target - timedelta(days=METER_LAG_DAYS)
            lagged_meter = [
                h.energy_mwh
                for h in inputs.meter
                if h.start.astimezone(timezone.get_fixed_timezone(180)).date() <= max_meter_day
            ]
            # Weight meter history by capacity in service so training changes alter output.
            meter_scale = 1.0
            if lagged_meter:
                mean_meter = sum(lagged_meter) / len(lagged_meter)
                training_dcs = [
                    next(
                        f.dc_mw
                        for f in reversed(inputs.plant.facts_by_date)
                        if f.first_day
                        <= h.start.astimezone(timezone.get_fixed_timezone(180)).date()
                    )
                    for h in inputs.meter
                    if h.start.astimezone(timezone.get_fixed_timezone(180)).date() <= max_meter_day
                ]
                mean_dc = sum(training_dcs) / len(training_dcs)
                meter_scale = 0.7 + 0.3 * (mean_meter / max(mean_dc, 1.0))
            target_fact = next(
                f for f in reversed(inputs.plant.facts_by_date) if f.first_day <= target
            )
            peak_mw = min(target_fact.export_limit_mw, target_fact.dc_mw * 0.6 * meter_scale)
            start, end = local_day_bounds(target, inputs.plant.timezone)
            count = (end - start) // HOUR
            hours = tuple(
                HourForecast(
                    start + idx * HOUR, round(peak_mw, 6) if 9 <= idx < 15 else 0.0, "blend"
                )
                for idx in range(count)
            )
            diagnostics = DayDiagnostics(
                dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, len(lagged_meter)
            )
            days.append(
                DayForecast(
                    target, status, used, hours, diagnostics, stages=sample_stages(len(hours))
                )
            )
        return MethodOutput(VERSION, tuple(days))

    return run


def _spend_ledger_snapshot() -> dict[str, object]:
    return {
        "usage": list(
            WeatherUsage.objects.order_by("pk").values_list(
                "pk",
                "calls",
                "billed_weight",
                "reported_weight",
                "ambiguous_calls",
                "ambiguous_weight",
            )
        ),
        "receipts": WeatherReceipt.objects.count(),
        "attempts": WeatherPurchaseAttempt.objects.count(),
        "point_spend": list(
            WeatherPointSpend.objects.order_by("pk").values_list("pk", "entry_calls")
        ),
        "hosted_runs": HostedRun.objects.count(),
        "opportunities": MorningOpportunity.objects.count(),
    }


def _settle_steady_state_feeds(until: datetime) -> None:
    """Mark enrolled feeds as caught up to `until`."""
    WeatherFeed.objects.update(
        recent_entry_complete_at=LIVE_SLOT,
        entry_complete_at=LIVE_SLOT,
        entry_remaining_items=0,
        forward_cursor=until,
        next_work_at=until,
        next_work_tier=1,
    )
    WeatherPointSpend.objects.update(
        extension_revision=1,
        extension_complete_at=LIVE_SLOT,
        extension_next_work_at=None,
    )
    WeatherExtensionSpan.objects.bulk_create(
        WeatherExtensionSpan(
            **point_fields(feed),
            first_day=date(2025, 1, 1),
            until_day=feed.entry_first_day,
            admitted_at=LIVE_SLOT,
        )
        for feed in WeatherFeed.objects.all()
    )


def _run_dispatch_until_idle(now: datetime, max_cycles: int = 10) -> None:
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(max_cycles):
        dispatch_cycle(actors, now)
        ran = False
        for queue in broker.queues.values():
            while True:
                try:
                    raw = queue.get_nowait()
                except Exception:
                    break
                message = Message.decode(raw)
                assert message.actor_name not in _FORBIDDEN_PROVIDER_ACTORS, (
                    f"Unexpected provider actor scheduled: {message.actor_name}"
                )
                actors[message.actor_name].fn(*message.args, **message.kwargs)
                ran = True
        if not ran:
            break


def _day_midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def _forecast_json(rp: ReplayPlant, day: date, resolution: int) -> dict[str, Any]:
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    response = client.get(url, {"date": day.isoformat(), "resolution_minutes": str(resolution)})
    assert response.status_code == 200, response.content
    return dict(response.json())


def _canonical_intervals(payload: Mapping[str, Any]) -> str:
    result = payload["result"]
    assert result is not None
    return canonical_json(
        {
            "resolution_minutes": result["resolution_minutes"],
            "energy_mwh": result["energy_mwh"],
            "intervals": [
                {
                    "start": row["start"],
                    "end": row["end"],
                    "energy_mwh": row["energy_mwh"],
                    "mean_power_mw": row["mean_power_mw"],
                }
                for row in result["intervals"]
            ],
        }
    )


def _normalize_stored_payloads(payloads: Mapping[str, Any]) -> dict[str, Any]:
    return {
        res: {**body, "configuration": {**body["configuration"], "id": 0}}
        for res, body in payloads.items()
    }


def _assert_stored_matches_timely(
    late: ReplayPlant, timely: ReplayPlant, slot_at: datetime, target: date
) -> None:
    timely_issue = MethodIssue.objects.get(plant=timely.plant, slot_at=slot_at, target_date=target)
    late_issue = MethodIssue.objects.get(plant=late.plant, slot_at=slot_at, target_date=target)
    latest_version = (
        MethodIssueVersion.objects.filter(issue=late_issue).order_by("-version_number").first()
    )
    late_payloads = latest_version.payloads if latest_version is not None else late_issue.payloads
    late_steps = latest_version.steps if latest_version is not None else late_issue.steps
    assert timely_issue.payloads is not None
    assert late_payloads is not None
    assert "60" in late_payloads
    assert "15" in late_payloads
    assert canonical_json(_normalize_stored_payloads(late_payloads)) == canonical_json(
        _normalize_stored_payloads(timely_issue.payloads)
    )
    assert canonical_json(late_steps) == canonical_json(timely_issue.steps)


def _judge_readings_as_they_came(rp: ReplayPlant, now: datetime) -> list[httpx.Request]:
    """The product looks for stops in all readings that arrive, and keeps the light it asked for."""
    requests: list[httpx.Request] = []
    answer_satellite_requests(rp.monkeypatch, satellite_provider(steady(400, 400), requests))
    readings_arrived(rp.plant.pk, _day_midnight(HISTORY_DAYS[0]), now)
    deliver_stop_judgement(rp.plant.pk)
    assert requests
    return requests


def _setup_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str,
    with_stations: bool = False,
    seed_weather: bool = False,
) -> tuple[ReplayPlant, list[httpx.Request]]:
    system, plant = neutral_plant(monkeypatch, label=label)
    plant.region.refresh_from_db()
    facts = enroll(system, plant, monkeypatch, rows=FACTS)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = meter_source(plant, system.member, name=f"Meter {label}")
    recorded_access(monkeypatch, settings)
    received_requests = weather_transport(monkeypatch)
    rp = ReplayPlant(system, plant, facts, configuration, connection, monkeypatch)
    rp.issue_with(_capacity_and_meter_method(rp.issued_calls))
    if with_stations:
        count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(
            day, kind="realtime_generation", value="25", collected_at=LIVE_SLOT - timedelta(hours=3)
        )
    if seed_weather:
        rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
        rp.named_runs(
            FIRST + timedelta(days=1),
            (Member.ICON_GLOBAL, Member.GFS),
            LIVE_SLOT - timedelta(hours=1),
        )
    return rp, received_requests


@pytest.mark.parametrize(
    "scenario",
    [
        "late_start",
        "shortened",
        "extended",
        "size_edit",
        "cancelled",
        "late_end",
    ],
)
def test_late_or_edited_partial_outage_matches_independent_timely_control_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    scenario: str,
) -> None:
    day0 = LIVE_SLOT.date()  # 2026-11-28
    day1 = FIRST  # 2026-11-29
    day2 = FIRST + timedelta(days=1)  # 2026-11-30
    day3 = FIRST + timedelta(days=2)  # 2026-12-01
    slot0 = LIVE_SLOT  # 2026-11-28 05:40 UTC -> issues day0, day1, day2
    slot1 = LIVE_SLOT + timedelta(days=1)  # 2026-11-29 05:40 UTC -> issues day1, day2, day3
    timely_at0 = slot0 - timedelta(
        hours=2
    )  # 2026-11-28 03:40 UTC (> day0 midnight 2026-11-27 21:00 UTC)
    timely_at1 = slot1 - timedelta(
        hours=2
    )  # 2026-11-29 03:40 UTC (> day1 midnight 2026-11-28 21:00 UTC)
    late_at = slot1 + timedelta(hours=4)

    # 1. Build independent timely control fixture with the final record state known before issuance.
    timely, _ = _setup_plant(
        monkeypatch, settings, label=f"timely-{scenario}", with_stations=True, seed_weather=True
    )
    timely.meters(
        day0, kind="realtime_generation", value="25", collected_at=slot1 - timedelta(hours=1)
    )

    if scenario == "late_start":
        timely.outage(
            _day_midnight(day0),
            None,
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
        timely.morning(slot0)
        timely.morning(slot1)
    elif scenario == "shortened":
        timely.outage(
            _day_midnight(HISTORY_DAYS[0]),
            _day_midnight(HISTORY_DAYS[2]),
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
        timely.morning(slot0)
        timely.morning(slot1)
    elif scenario == "extended":
        timely.outage(
            _day_midnight(HISTORY_DAYS[1]),
            None,
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
        timely.morning(slot0)
        timely.morning(slot1)
    elif scenario == "size_edit":
        timely.outage(
            _day_midnight(day0),
            None,
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=50.0,
        )
        timely.morning(slot0)
        timely.morning(slot1)
    elif scenario == "cancelled":
        timely.morning(slot0)
        timely.morning(slot1)
    elif scenario == "late_end":
        timely_inc = timely.outage(
            _day_midnight(day0),
            None,
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
        timely.morning(slot0)
        timely.at(timely_at1)
        finish_incident(
            WorkspaceMember(timely.system.member),
            timely.system.tenant.pk,
            timely.system.region.pk,
            timely.plant.pk,
            incident_id=timely_inc.pk,
            expected_revision=timely_inc.revision,
            ends_at=_day_midnight(day1),
        )
        timely.morning(slot1)

    # 2. Build late/edited fixture starting from an earlier (wrong/missing) record state.
    late, provider_requests = _setup_plant(
        monkeypatch, settings, label=f"late-{scenario}", with_stations=True
    )
    late.meters(
        day0, kind="realtime_generation", value="25", collected_at=slot1 - timedelta(hours=1)
    )

    initial_incident = None
    if scenario == "shortened":
        initial_incident = late.outage(
            _day_midnight(HISTORY_DAYS[0]),
            _day_midnight(day0),
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
    elif scenario == "extended":
        initial_incident = late.outage(
            _day_midnight(HISTORY_DAYS[1]),
            _day_midnight(HISTORY_DAYS[2]),
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
    elif scenario in ("size_edit", "cancelled", "late_end"):
        initial_incident = late.outage(
            _day_midnight(day0),
            None,
            recorded_at=timely_at0,
            effect="reduced_capacity",
            panels_mw=60.0,
        )

    late.morning(slot0)
    late.morning(slot1)
    satellite_requests = _judge_readings_as_they_came(late, slot1)

    # Snapshot immutable as-issued MethodIssue payloads and spend ledger before the late edit.
    as_issued_before = {
        (row.slot_at, row.target_date): (
            canonical_json(row.payloads),
            canonical_json(row.steps),
        )
        for row in MethodIssue.objects.filter(plant=late.plant)
    }
    _settle_steady_state_feeds(late_at + timedelta(days=5))
    requests_before = len(provider_requests), len(satellite_requests)
    ledger_before = _spend_ledger_snapshot()

    # Apply the late record change at late_at.
    late.at(late_at)
    if scenario == "late_start":
        late.outage(
            _day_midnight(day0),
            None,
            recorded_at=late_at,
            effect="reduced_capacity",
            panels_mw=60.0,
        )
    elif scenario == "shortened":
        assert initial_incident is not None
        save_incident(
            WorkspaceMember(late.system.member),
            late.system.tenant.pk,
            late.system.region.pk,
            late.plant.pk,
            incident_id=initial_incident.pk,
            expected_revision=initial_incident.revision,
            kind="grid",
            title="Shortened",
            notes="",
            starts_at=_day_midnight(HISTORY_DAYS[0]),
            ends_at=_day_midnight(HISTORY_DAYS[2]),
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=60.0,
        )
    elif scenario == "extended":
        assert initial_incident is not None
        save_incident(
            WorkspaceMember(late.system.member),
            late.system.tenant.pk,
            late.system.region.pk,
            late.plant.pk,
            incident_id=initial_incident.pk,
            expected_revision=initial_incident.revision,
            kind="grid",
            title="Extended",
            notes="",
            starts_at=_day_midnight(HISTORY_DAYS[1]),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=60.0,
        )
    elif scenario == "size_edit":
        assert initial_incident is not None
        save_incident(
            WorkspaceMember(late.system.member),
            late.system.tenant.pk,
            late.system.region.pk,
            late.plant.pk,
            incident_id=initial_incident.pk,
            expected_revision=initial_incident.revision,
            kind="grid",
            title="Resized",
            notes="",
            starts_at=_day_midnight(day0),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=50.0,
        )
    elif scenario == "cancelled":
        assert initial_incident is not None
        late.cancel(initial_incident, late_at)
    elif scenario == "late_end":
        assert initial_incident is not None
        finish_incident(
            WorkspaceMember(late.system.member),
            late.system.tenant.pk,
            late.system.region.pk,
            late.plant.pk,
            incident_id=initial_incident.pk,
            expected_revision=initial_incident.revision,
            ends_at=_day_midnight(day1),
        )

    late.at(late_at + timedelta(minutes=1))
    _run_dispatch_until_idle(late_at + timedelta(minutes=1))

    # Zero weather provider HTTP requests and unchanged spend ledger across the update cycle, in
    # which the hours that the change gave back were judged by the light already kept.
    assert (len(provider_requests), len(satellite_requests)) == requests_before
    assert _spend_ledger_snapshot() == ledger_before
    late.plant.refresh_from_db()
    assert late.plant.stop_judgement_due_at is None

    # Original live MethodIssue rows must remain byte-identical.
    as_issued_after = {
        (row.slot_at, row.target_date): (
            canonical_json(row.payloads),
            canonical_json(row.steps),
        )
        for row in MethodIssue.objects.filter(plant=late.plant)
    }
    assert as_issued_after == as_issued_before

    # Compare complete stored payloads ("60" and "15") and steps AND public Forecast reads.
    read_moment = datetime(day3.year, day3.month, day3.day, 12, tzinfo=UTC)
    late.at(read_moment)
    compare_days = (day2,) if scenario == "late_end" else (day1, day2)
    for target in compare_days:
        _assert_stored_matches_timely(late, timely, slot1, target)
        for res in (60, 15):
            assert _canonical_intervals(_forecast_json(late, target, res)) == _canonical_intervals(
                _forecast_json(timely, target, res)
            )


def test_today_call_clamped_replay_matches_timely_today_issue_with_pre_cutoff_meters(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    today = LIVE_SLOT.date()  # 2026-11-28
    timely_at = LIVE_SLOT - timedelta(hours=2)
    late_at = LIVE_SLOT + timedelta(hours=1)

    timely, _ = _setup_plant(monkeypatch, settings, label="timely-today", seed_weather=True)
    timely.meters(
        today,
        kind="realtime_generation",
        value="30",
        collected_at=LIVE_SLOT - timedelta(minutes=10),
    )
    timely.outage(
        _day_midnight(today), None, recorded_at=timely_at, effect="reduced_capacity", panels_mw=55.0
    )
    timely.morning(LIVE_SLOT)

    late, provider_requests = _setup_plant(monkeypatch, settings, label="late-today")
    late.meters(
        today,
        kind="realtime_generation",
        value="30",
        collected_at=LIVE_SLOT - timedelta(minutes=10),
    )
    late.morning(LIVE_SLOT)

    _settle_steady_state_feeds(late_at + timedelta(days=5))
    requests_before = len(provider_requests)
    ledger_before = _spend_ledger_snapshot()

    late.outage(
        _day_midnight(today), None, recorded_at=late_at, effect="reduced_capacity", panels_mw=55.0
    )

    late.at(late_at + timedelta(minutes=1))
    _run_dispatch_until_idle(late_at + timedelta(minutes=1))

    assert len(provider_requests) == requests_before
    assert _spend_ledger_snapshot() == ledger_before

    _assert_stored_matches_timely(late, timely, LIVE_SLOT, today)
    late.at(late_at + timedelta(minutes=5))
    for res in (60, 15):
        assert _canonical_intervals(_forecast_json(late, today, res)) == _canonical_intervals(
            _forecast_json(timely, today, res)
        )
