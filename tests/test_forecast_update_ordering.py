from datetime import date, timedelta

import pytest
from django.conf import LazySettings
from django.db import IntegrityError, transaction
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.orchestration.background import (
    dispatch_background,
    dispatch_forward_forecast_updates,
)
from pyracast.orchestration.kinds import (
    FORECAST_UPDATE,
    FORECAST_UPDATE_FORWARD,
    register_actors,
)
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
)
from tests.support.forecast_replay import FIRST, HOUR, ReplayPlant, replay_plant
from tests.support.method_issues import (
    HISTORY_FROM,
    LIVE_SLOT,
    TRACKING_ARRAYS,
    VERSION,
    count_stations,
    sample_stages,
)

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


def _dc_scaled_method(inputs: MethodInput) -> MethodOutput:
    days: list[DayForecast] = []
    for day in inputs.target_days:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        fact = next(f for f in reversed(inputs.plant.facts_by_date) if f.first_day <= day)
        power = min(fact.dc_mw * 0.5, fact.export_limit_mw)
        count = (end - start) // HOUR
        used = (Member.ICON_GLOBAL, Member.GFS)
        hours = tuple(
            HourForecast(start + idx * HOUR, power if 9 <= idx < 15 else 0.0, "blend")
            for idx in range(count)
        )
        diagnostics = DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30)
        days.append(
            DayForecast(day, "issued", used, hours, diagnostics, stages=sample_stages(len(hours)))
        )
    return MethodOutput(VERSION, tuple(days))


def _seed_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str,
    seed_weather: bool = False,
) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings, label=label)
    rp.issue_with(_dc_scaled_method)
    count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    if seed_weather:
        rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
        rp.named_runs(
            FIRST + timedelta(days=1),
            (Member.ICON_GLOBAL, Member.GFS),
            LIVE_SLOT - timedelta(hours=1),
        )
    return rp


def _pop_sent_state_ids(broker: StubBroker, actor_name: str) -> list[int]:
    ids: list[int] = []
    for queue in broker.queues.values():
        while True:
            try:
                raw = queue.get_nowait()
            except Exception:
                break
            msg = Message.decode(raw)
            if msg.actor_name == actor_name:
                ids.append(int(msg.args[0]))
    return ids


def test_three_bands_skip_superseded_forward_and_order_tomorrow_before_today_before_d2(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="bands_fwd", seed_weather=True)
    slot0 = LIVE_SLOT  # 2026-11-28: issues day0 (Nov 28), day1 (Nov 29), day2 (Nov 30)
    slot1 = LIVE_SLOT + timedelta(
        days=1
    )  # 2026-11-29: issues day1 (today), day2 (tomorrow), day3 (D+2)
    day1 = slot1.date()  # today = 2026-11-29
    day2 = day1 + timedelta(days=1)  # tomorrow = 2026-11-30
    day3 = day1 + timedelta(days=2)  # D+2 = 2026-12-01

    rp.morning(slot0)
    rp.named_runs(day3, (Member.ICON_GLOBAL, Member.GFS), slot1 - timedelta(hours=1))
    rp.morning(slot1)

    # Create a newer catch-up today issue superseding slot1's post-cutoff today issue
    # (so slot1's today issue gets NO update at all!), plus a newer call covering ONLY D+2 (day3)
    # so day3 is isolated in Band 1 while slot1's ahead call covers tomorrow (day2) in Band 0.
    today_catchup_slot = slot1 + timedelta(minutes=5)
    slot1_today = MethodIssue.objects.get(plant=rp.plant, slot_at=slot1, target_date=day1)
    MethodIssue.objects.create(
        plant=rp.plant,
        configuration=slot1_today.configuration,
        capacity=slot1_today.capacity,
        facts=slot1_today.facts,
        version=slot1_today.version,
        slot_at=today_catchup_slot,
        reference_at=today_catchup_slot,
        target_date=day1,
        cutoff_at=slot1_today.cutoff_at,
        issued_at=today_catchup_slot,
        mode="paid",
        origin=slot1_today.origin,
        status=slot1_today.status,
        inputs={**slot1_today.inputs, "target_days": [day1.isoformat()]},
        diagnostics=slot1_today.diagnostics,
        payloads=slot1_today.payloads,
        outage_scenarios=slot1_today.outage_scenarios,
        steps=slot1_today.steps,
        stages=slot1_today.stages,
    )
    d2_slot = slot1 + timedelta(minutes=10)
    slot1_d2 = MethodIssue.objects.get(plant=rp.plant, slot_at=slot1, target_date=day3)
    MethodIssue.objects.create(
        plant=rp.plant,
        configuration=slot1_d2.configuration,
        capacity=slot1_d2.capacity,
        facts=slot1_d2.facts,
        version=slot1_d2.version,
        slot_at=d2_slot,
        reference_at=d2_slot,
        target_date=day3,
        cutoff_at=slot1_d2.cutoff_at,
        issued_at=d2_slot,
        mode="paid",
        origin=slot1_d2.origin,
        status=slot1_d2.status,
        inputs={**slot1_d2.inputs, "target_days": [day3.isoformat()]},
        diagnostics=slot1_d2.diagnostics,
        payloads=slot1_d2.payloads,
        outage_scenarios=slot1_d2.outage_scenarios,
        steps=slot1_d2.steps,
        stages=slot1_d2.stages,
    )

    # Make tomorrow (day2) and D+2 (day3) training-only via a full stop on HISTORY_DAYS[-1],
    # while today (day1) has a DIRECT capacity revision (day2+ keep original 100 MW!).
    t_edit = d2_slot + timedelta(minutes=5)
    stop_start, stop_end = local_day_bounds(HISTORY_DAYS[-1], ZONE)
    rp.outage(stop_start, stop_end, recorded_at=t_edit, effect="plant_stopped")
    rp.capacity(
        (
            Row(1, HISTORY_FROM, 70, 92, arrays=TRACKING_ARRAYS),
            Row(2, day1, 70, 80, arrays=TRACKING_ARRAYS),
            Row(3, day2, 76, 100, arrays=TRACKING_ARRAYS),
        ),
        t_edit + timedelta(seconds=10),
    )

    sweep_at = t_edit + timedelta(minutes=1)
    rp.at(sweep_at)
    reconcile_forecast_updates(sweep_at)

    # Superseded post-cutoff today issue (slot1 today) MUST NOT be queued at all!
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, slot_at=slot1, call_scope="today"
    ).exists()
    # Superseded day-ahead slot0 MUST NOT enter the forward lane (demotes to background band 2).
    st_slot0 = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=slot0, call_scope="ahead")
    assert st_slot0.lane == ForecastUpdateLane.BACKGROUND
    assert st_slot0.priority_band == 2

    st_tomorrow = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=slot1, call_scope="ahead")
    st_today = ForecastUpdateState.objects.get(
        plant=rp.plant, slot_at=today_catchup_slot, call_scope="today"
    )
    st_d2 = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=d2_slot, call_scope="ahead")

    # Band 0: tomorrow (even training-only!) and today (direct); Band 1: D+2.
    assert st_tomorrow.priority_band == 0
    assert st_tomorrow.focus_date == day2
    assert st_today.priority_band == 0
    assert st_today.focus_date == day1
    assert st_d2.priority_band == 1
    assert st_d2.focus_date == day3

    # Dispatch order MUST be: tomorrow (Band 0) -> today (Band 0) -> D+2 (Band 1).
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )
    broker = StubBroker()
    actors = register_actors(broker)
    fwd_actor = actors[FORECAST_UPDATE_FORWARD.actor]
    dispatched: list[int] = []
    run_at = sweep_at + timedelta(minutes=1)
    for _ in range(3):
        rp.at(run_at)
        assert dispatch_forward_forecast_updates(fwd_actor, now=run_at) == 1
        [sent_id] = _pop_sent_state_ids(broker, FORECAST_UPDATE_FORWARD.actor)
        dispatched.append(sent_id)
        deliver_forecast_update(sent_id, bypass_admission=True)
        run_at += timedelta(seconds=10)
    assert dispatched == [st_tomorrow.pk, st_today.pk, st_d2.pk]

    # Check constraint rejects priority_band > 2.
    with pytest.raises(IntegrityError), transaction.atomic():
        ForecastUpdateState.objects.create(
            plant=rp.plant,
            reference_at=slot1,
            slot_at=slot1,
            call_scope="ahead",
            lane=ForecastUpdateLane.BACKGROUND,
            priority_band=3,
            focus_date=day1,
            automatic_candidate=True,
            target_call_fingerprint="a" * 64,
            due_since=run_at,
            status=ForecastUpdateStatus.PENDING,
            available_at=run_at,
        )


def test_past_band_orders_direct_before_training_newest_first_and_rotates_on_400_day_span(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp_a = _seed_plant(monkeypatch, settings, label="rot_a", seed_weather=True)
    rp_b = _seed_plant(monkeypatch, settings, label="rot_b", seed_weather=False)

    # Extend both plants' capacity history back >410 days so a 400-day past span is valid.
    early_day = LIVE_SLOT.date() - timedelta(days=430)
    for rp in (rp_a, rp_b):
        rp.capacity(
            (
                Row(1, early_day, 70, 92, arrays=TRACKING_ARRAYS),
                Row(2, date(2026, 11, 30), 76, 100, arrays=TRACKING_ARRAYS),
            ),
            LIVE_SLOT - timedelta(days=10),
        )
        rp.morning(LIVE_SLOT)

    # Plant A: past day-ahead issues at offsets 2 (training-only tail), 10 (direct newest),
    # 12 (direct), and 400 (direct oldest, >365 days old) before today = LIVE_SLOT.date() + 10.
    today = LIVE_SLOT.date() + timedelta(days=10)
    read_at = local_day_bounds(today, ZONE)[0] + timedelta(hours=12)

    def seed_past_issues(rp: ReplayPlant, offsets: tuple[int, ...]) -> dict[int, MethodIssue]:
        template = rp.issue_on(FIRST)
        created: dict[int, MethodIssue] = {}
        for offset in offsets:
            day = today - timedelta(days=offset)
            slot = local_day_bounds(day - timedelta(days=1), ZONE)[0] + timedelta(
                hours=8, minutes=40
            )
            cutoff = local_day_bounds(day, ZONE)[0]
            created[offset] = MethodIssue.objects.create(
                plant=rp.plant,
                configuration=template.configuration,
                capacity=template.capacity,
                facts=template.facts,
                version=template.version,
                slot_at=slot,
                reference_at=slot,
                target_date=day,
                cutoff_at=cutoff,
                issued_at=slot,
                mode="paid",
                origin=template.origin,
                status=template.status,
                inputs={**template.inputs, "target_days": [day.isoformat()]},
                diagnostics=template.diagnostics,
                payloads=template.payloads,
                outage_scenarios=template.outage_scenarios,
                steps=template.steps,
                stages=template.stages,
            )
        return created

    seed_past_issues(rp_a, (2, 10, 12, 400))
    seed_past_issues(rp_b, (15, 20))

    # Plant A: 400-day partial outage [today-400 .. today-10] -> offsets 10, 12, 400 direct;
    # offset 2 is inside [e+1..e+31] training tail (directly_covered=False).
    a_start, _ = local_day_bounds(today - timedelta(days=400), ZONE)
    _, a_end = local_day_bounds(today - timedelta(days=10), ZONE)
    rp_a.outage(
        a_start,
        a_end,
        recorded_at=read_at - timedelta(minutes=5),
        effect="reduced_capacity",
        panels_mw=60.0,
    )

    # Plant B: partial outage covering [today-20 .. today-15] (older than Plant A's today-10!).
    b_start, _ = local_day_bounds(today - timedelta(days=20), ZONE)
    _, b_end = local_day_bounds(today - timedelta(days=15), ZONE)
    rp_b.outage(
        b_start,
        b_end,
        recorded_at=read_at - timedelta(minutes=5),
        effect="reduced_capacity",
        panels_mw=60.0,
    )

    sweep_at = read_at - timedelta(minutes=1)
    rp_a.at(sweep_at)
    reconcile_forecast_updates(sweep_at)
    # Remove the initial LIVE_SLOT states so only the controlled past states compete.
    ForecastUpdateState.objects.filter(slot_at=LIVE_SLOT).delete()

    states_a = list(ForecastUpdateState.objects.filter(plant=rp_a.plant))
    states_b = list(ForecastUpdateState.objects.filter(plant=rp_b.plant))
    assert len(states_a) == 4
    assert len(states_b) == 2
    # Every past state uses Band 2 (no special >365-day band, no bands 3/4/5).
    assert all(s.priority_band == 2 for s in (*states_a, *states_b))
    by_day_a = {s.focus_date: s for s in states_a}
    assert by_day_a[today - timedelta(days=10)].directly_covered is True
    assert by_day_a[today - timedelta(days=400)].directly_covered is True
    assert by_day_a[today - timedelta(days=2)].directly_covered is False

    # Drive actual background dispatch + claim/delivery (outside update window at 12:00 UTC).
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )
    WeatherFeed.objects.all().delete()
    broker = StubBroker()
    actors = register_actors(broker)
    bg_actors = {
        BackgroundKind.FORECAST_UPDATE: actors[FORECAST_UPDATE.actor],
    }
    served: list[tuple[int, date]] = []
    run_at = read_at
    for _ in range(6):
        rp_a.at(run_at)
        assert dispatch_background(bg_actors, now=run_at) == 1
        [state_id] = _pop_sent_state_ids(broker, FORECAST_UPDATE.actor)
        st = ForecastUpdateState.objects.get(pk=state_id)
        served.append((st.plant_id, st.focus_date))
        deliver_forecast_update(state_id, bypass_admission=True)
        run_at += timedelta(seconds=10)

    # Must rotate fairly between Plant A and Plant B (A's 400-day span does NOT starve B!),
    # and within Plant A serve direct newest-first (10 -> 12 -> 400) before training-only (2)!
    assert served == [
        (rp_a.plant.pk, today - timedelta(days=10)),
        (rp_b.plant.pk, today - timedelta(days=15)),
        (rp_a.plant.pk, today - timedelta(days=12)),
        (rp_b.plant.pk, today - timedelta(days=20)),
        (rp_a.plant.pk, today - timedelta(days=400)),
        (rp_a.plant.pk, today - timedelta(days=2)),
    ]


def test_forward_lane_rotates_fairly_across_plants_in_same_band_and_focus_date(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp_a = _seed_plant(monkeypatch, settings, label="fwd_rot_a", seed_weather=True)
    rp_b = _seed_plant(monkeypatch, settings, label="fwd_rot_b", seed_weather=False)
    rp_a.morning(LIVE_SLOT)
    rp_b.morning(LIVE_SLOT)

    t1 = LIVE_SLOT + timedelta(hours=1)
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp_a.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp_b.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    sweep_at = t1 + timedelta(minutes=1)
    rp_a.at(sweep_at)
    reconcile_forecast_updates(sweep_at)

    # Delete Plant B's ahead row so Plant A runs tomorrow first (advancing cursor to A),
    # then both A and B compete at Band 0 focus_date=today -> rotation MUST serve B before A!
    ForecastUpdateState.objects.filter(plant=rp_b.plant, call_scope="ahead").delete()
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )

    broker = StubBroker()
    actors = register_actors(broker)
    fwd_actor = actors[FORECAST_UPDATE_FORWARD.actor]
    served: list[tuple[int, str]] = []
    run_at = sweep_at + timedelta(minutes=1)
    for _ in range(3):
        rp_a.at(run_at)
        assert dispatch_forward_forecast_updates(fwd_actor, now=run_at) == 1
        [state_id] = _pop_sent_state_ids(broker, FORECAST_UPDATE_FORWARD.actor)
        st = ForecastUpdateState.objects.get(pk=state_id)
        served.append((st.plant_id, st.call_scope))
        deliver_forecast_update(state_id, bypass_admission=True)
        run_at += timedelta(seconds=10)

    assert served == [
        (rp_a.plant.pk, "ahead"),
        (rp_b.plant.pk, "today"),
        (rp_a.plant.pk, "today"),
    ]


def test_training_tail_admits_the_call_at_day_31_with_its_day_32_sibling(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.forecast_update_scope import assess_plant_due_calls

    rp = _seed_plant(monkeypatch, settings, label="tail")
    rp.morning()
    next_slot = LIVE_SLOT + timedelta(days=1)
    rp.named_runs(
        FIRST + timedelta(days=2), (Member.ICON_GLOBAL, Member.GFS), next_slot - timedelta(hours=1)
    )
    rp.morning(next_slot)
    last = FIRST - timedelta(days=31)
    start, end = local_day_bounds(last, ZONE)
    now = LIVE_SLOT + timedelta(days=5)
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    ahead = [
        call
        for call in assess_plant_due_calls(rp.plant, now)
        if call.call_key.call_scope == "ahead"
    ]
    assert [item.call_key.slot_at for item in ahead] == [LIVE_SLOT]
    assert ahead[0].target_days == (last + timedelta(days=31), last + timedelta(days=32))
    assert not ahead[0].directly_covered
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert rp.issue_on(last + timedelta(days=32)).versions.count() == 1
