"""PostgreSQL proofs for early open-store hosted run collection, morning reuse and renewals."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from unittest.mock import MagicMock

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import close_old_connections
from django.utils import timezone

from pyracast import update_clock
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.answers import _candidate, admit_answer
from pyracast.hosted_weather.contracts import VALUE_ARRAYS
from pyracast.hosted_weather.coordination import lock_item, reserve_attempt
from pyracast.hosted_weather.models import (
    AttemptPurpose,
    HostedRun,
    HostedRunWithdrawal,
    QualityDecision,
    WeatherFeed,
    WeatherReceipt,
    WeatherService,
    WithdrawalReplacementState,
)
from pyracast.hosted_weather.plan import (
    HistoryItem,
    forward_boundary,
    forward_published_items,
)
from pyracast.hosted_weather.selection import evaluate_held_weather, held_named_runs
from pyracast.method_forecasts import inputs
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.refresh import Run as RefreshRun
from pyracast.method_forecasts.refresh import Shown, newer_for_day
from pyracast.method_forecasts.refresh_reads import refresh_plans
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.openmeteo.access import Access, Mode
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.openmeteo.client import FORECAST_PATH
from pyracast.openmeteo.fetch import fetch_from_files, weather_parameters
from pyracast.openmeteo.public_store import child as store_child
from pyracast.openmeteo.series import HOUR, HourWindow, Model, Point
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.weather_centres import collection, point_history
from pyracast.weather_centres.models import CentreRunState
from pyracast.weather_centres.runs import (
    HOSTED_MODELS,
    Road,
    Run,
    Source,
    aifs_runs,
    gfs_evening_run,
    ifs_runs,
)
from tests.support.hosted_weather import POINT
from tests.support.method_issues import open_point_feed
from tests.support.morning import (
    DAY,
    GATE_ICON,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
    hold_run,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.public_store import (
    RECORDED,
    PublicStore,
    StoredObject,
    reader_of,
    recorded_run,
    recorded_store,
    served,
)
from tests.support.weather_centres import deliver, live_plant, live_point_feed
from tests.support.weather_loads import (
    ENTRY_START,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    read_by_one_reader,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as scenario
from tests.support.weather_roads import STORE, asked, centre_keeps, weather_roads

__all__ = ["morning", "scenario"]

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = timedelta(minutes=1)
GATE_IFS = gate_run(Member.IFS025, REFERENCE)
GATE_AIFS = gate_run(Member.AIFS025, REFERENCE)
GATE_GFS = gate_run(Member.GFS, REFERENCE)


@pytest.fixture(autouse=True)
def silent_weather_centres() -> None:
    """Override conftest's no-op dispatcher so this module exercises real dispatch."""


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"{request.url.host} was asked")


def _recorded_answer(model: Model, lat: float = 39.0, lon: float = 35.0) -> dict[str, Any]:
    for entry in RECORDED["answers"]:
        if entry["model"] == model.value and entry["latitude"] == lat and entry["longitude"] == lon:
            return cast("dict[str, Any]", entry)
    raise AssertionError(f"missing recorded answer for {model} at ({lat}, {lon})")


def _store_payload_for(
    model: Model, point: Point, run_at: datetime, *, scale: float = 1.0
) -> dict[str, object]:
    """Builds a valid store payload matching `weather()` for a point and 72 h run."""
    _, params = weather_parameters(
        model, point, HourWindow(run_at, run_at + 71 * HOUR), suffix="", run=run_at
    )
    response = weather(httpx.Request("GET", f"https://{STORE}{FORECAST_PATH}", params=params))
    payload: dict[str, object] = deepcopy(response.json())
    if scale != 1.0:
        hourly = payload["hourly"]
        assert isinstance(hourly, dict)
        for key in ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation"):
            values = hourly[key]
            assert isinstance(values, list)
            hourly[key] = [None if v is None else round(float(v) * scale, 2) for v in values]
    return payload


def _snapshot_row(row: HostedRun) -> dict[str, object]:
    ev = row.evidence
    return {
        "model": row.model,
        "kind": row.kind,
        "run_time": row.run_time,
        "first_hour": row.first_hour,
        "hour_count": row.hour_count,
        "latitude": row.latitude,
        "longitude": row.longitude,
        "mode": row.mode,
        "cell_latitude": row.cell_latitude,
        "cell_longitude": row.cell_longitude,
        "elevation_m": row.elevation_m,
        "sha256": row.sha256,
        "arrays": {name: getattr(row, name) for name in VALUE_ARRAYS},
        "contract_version": ev.contract_version,
        "contract_sha256": ev.contract_sha256,
        "domain_evidence": ev.domain_evidence,
        "provenance_sha256": ev.provenance_sha256,
        "masks": tuple(getattr(ev, f"{name}_mask") for name in VALUE_ARRAYS),
    }


def test_hosted_runs_stored_by_collector_match_morning_rows_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real loopback PublicStore + child: collector rows equal morning rows byte for byte."""
    entry = _recorded_answer(Model.ECMWF_IFS025, 39.0, 35.0)
    run_at = recorded_run(entry)
    now = run_at + timedelta(hours=7, minutes=20)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    # Open two plant points covered by the recorded S3 fixture so one batch reads both.
    live_point_feed(39.0, 35.0, "Europe/Istanbul", now - DAY)
    live_point_feed(36.8, 30.4, "Europe/Istanbul", now - DAY)

    store = recorded_store()
    with served(store) as address:
        monkeypatch.setattr(store_child, "PROGRAM", reader_of(address))
        monkeypatch.setattr(collection, "read_runs_apart", store_child.read_runs_apart)

        deliver(Run(Source.IFS, run_at))

    collected_rows = list(
        HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at)
        .select_related("evidence", "availability")
        .order_by("latitude")
    )
    assert len(collected_rows) == 2
    assert all(hasattr(r, "availability") for r in collected_rows)
    by_point_collector = {
        (float(r.latitude), float(r.longitude)): _snapshot_row(r) for r in collected_rows
    }

    assert (
        held_named_runs([(Model.ECMWF_IFS025, run_at)], [Point(39.0, 30.4), Point(36.8, 35.0)], now)
        == {}
    )

    # State row recorded arrival once all points were stored.
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
    assert state.held_at == now
    assert state.first_seen_at == now
    assert state.last_error == ""

    # Compare byte-for-byte against the morning store path (_candidate + admit_answer) on the
    # exact same public store bytes at (39.0, 35.0): every field matches and admit_answer reuses it.
    with served(recorded_store()) as address:
        monkeypatch.setattr(store_child, "PROGRAM", reader_of(address))
        raw = store_child.read_runs_apart(
            Model.ECMWF_IFS025, [Point(39.0, 35.0)], run_at, 73, 30.0
        )[0]
    validated = store_child.point_answer(raw)
    access = Access(key="", production=True).by(OpenMeteoRoad.STORE)
    window = HourWindow(run_at, run_at + 3 * DAY)
    series = fetch_from_files(
        lambda *_a: validated,
        access,
        Model.ECMWF_IFS025,
        Point(39.0, 35.0),
        run_at,
        window,
        now=lambda: now,
    )
    item = HistoryItem(Model.ECMWF_IFS025, "single_run", run_at, window)
    from django.db import transaction

    with transaction.atomic():
        recheck = lock_item(Point(39.0, 35.0), Mode.PAID, item)
        candidate = _candidate(recheck, series, 1)
        assert by_point_collector[(39.0, 35.0)] == _snapshot_row(candidate)
        attempt = reserve_attempt(
            recheck, 2, now, purpose=AttemptPurpose.INITIAL, slot=now, opportunity=now
        )
        admitted = admit_answer(attempt, series, lambda: now)
    assert admitted is True
    assert attempt.quality_decision == QualityDecision.REUSED_EQUAL
    assert attempt.stored_run_id == collected_rows[1].pk
    assert (
        HostedRun.objects.filter(
            latitude=39, longitude=35, model=Model.ECMWF_IFS025.value, first_hour=run_at
        ).count()
        == 1
    )


def test_morning_look_finds_prestored_runs_and_asks_store_only_for_gfs_00(
    morning: Morning,
) -> None:
    """08:40 morning round asks store ONLY for GFS 00 when IFS/AIFS/GFS 18 + ICON 00 are held."""
    morning_version(morning)
    WeatherService.objects.filter(mode=OpenMeteoRoad.PAID.value).update(in_use=False)
    weather_roads(morning, weather, free=_never)

    def _prestore(source: Source, run_at: datetime) -> None:
        model = HOSTED_MODELS[source]
        payload = _store_payload_for(model, POINT, run_at)
        morning.monkeypatch.setattr(
            collection,
            "read_runs_apart",
            lambda _m, pts, _r, _h, _s: [deepcopy(payload) for _ in pts],
        )
        morning.now = run_at + timedelta(hours=7)
        deliver(Run(source, run_at))

    _prestore(Source.IFS, GATE_IFS)
    _prestore(Source.AIFS, GATE_AIFS)
    _prestore(Source.GFS, GATE_GFS - timedelta(hours=6))
    centre_keeps(GATE_ICON, POINT)

    morning.received.clear()
    morning.cycle(REFERENCE + TICK)
    assert morning.job().status == "succeeded"
    assert asked(morning) == [("store", Model.GFS_GLOBAL.value)]
    issued = morning.rows().get(reference_at=REFERENCE, target_date=TOMORROW)
    assert issued.inputs["target_runs"][Member.IFS025]["initialised_at"] == GATE_IFS.isoformat()
    assert issued.inputs["target_runs"][Member.AIFS025]["initialised_at"] == GATE_AIFS.isoformat()
    assert issued.inputs["target_runs"][Member.GFS]["initialised_at"] == GATE_GFS.isoformat()


def test_one_missing_run_overnight_is_still_fetched_at_morning_round(morning: Morning) -> None:
    """If IFS 18 was absent all night, 08:40 fetches IFS 18 and GFS 00 via the normal path."""
    morning_version(morning)
    WeatherService.objects.filter(mode=OpenMeteoRoad.PAID.value).update(in_use=False)
    weather_roads(morning, weather, free=_never)

    for source, run_at in (
        (Source.AIFS, GATE_AIFS),
        (Source.GFS, GATE_GFS - timedelta(hours=6)),
    ):
        payload = _store_payload_for(HOSTED_MODELS[source], POINT, run_at)
        morning.monkeypatch.setattr(
            collection,
            "read_runs_apart",
            lambda _m, pts, _r, _h, _s, p=payload: [deepcopy(p) for _ in pts],
        )
        morning.now = run_at + timedelta(hours=7)
        deliver(Run(source, run_at))
    centre_keeps(GATE_ICON, POINT)

    morning.received.clear()
    morning.cycle(REFERENCE + TICK)
    assert morning.job().status == "succeeded"
    assert sorted(asked(morning)) == sorted(
        [("store", Model.ECMWF_IFS025.value), ("store", Model.GFS_GLOBAL.value)]
    )


def test_history_at_1225_buys_nothing_when_hosted_runs_held_and_plans_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When collector pre-stored IFS/AIFS 18 & 00, 12:25 history sees them ready (0 buys)."""
    day = date(2026, 12, 3)
    noon = datetime(2026, 12, 3, 9, 25, tzinfo=UTC)
    live_point_feed(POINT.latitude, POINT.longitude, "Europe/Istanbul", noon - 5 * DAY)

    ifs_00 = datetime(2026, 12, 3, 0, tzinfo=UTC)
    prestored = (
        (Source.IFS, datetime(2026, 12, 2, 18, tzinfo=UTC)),
        (Source.AIFS, datetime(2026, 12, 2, 18, tzinfo=UTC)),
        (Source.AIFS, datetime(2026, 12, 3, 0, tzinfo=UTC)),
    )
    for source, run_at in prestored:
        payload = _store_payload_for(HOSTED_MODELS[source], POINT, run_at)
        monkeypatch.setattr(
            collection,
            "read_runs_apart",
            lambda _m, pts, _r, _h, _s, p=payload: [deepcopy(p) for _ in pts],
        )
        monkeypatch.setattr(timezone, "now", lambda t=run_at: t + timedelta(hours=7))
        deliver(Run(source, run_at))

    until, _ = forward_boundary(noon)
    planned = [item for _, item in forward_published_items(until - DAY, until)]
    wanted_keys = {
        *((HOSTED_MODELS[src], rt) for src, rt in prestored),
        (Model.ECMWF_IFS025, ifs_00),
    }
    required: dict[HistoryItem, tuple[date, ...]] = {
        item: (day,) for item in planned if (item.model, item.run_time) in wanted_keys
    }
    assert len(required) == 4
    # Before IFS 00 arrives: 3 held runs are ready (0 buys), only IFS 00 is missing and buyable.
    held_before = evaluate_held_weather(
        POINT, Mode.PAID, required, cutoff=noon, zone="Europe/Istanbul"
    )
    missing = [
        (item.model, item.run_time)
        for item, status in held_before.items()
        if not status.ready and status.buyable(noon)
    ]
    assert missing == [(Model.ECMWF_IFS025, ifs_00)]

    # Once collector delivers IFS 00 -> all 4 are ready and NOT buyable at 12:25!
    ifs_payload = _store_payload_for(Model.ECMWF_IFS025, POINT, ifs_00)
    monkeypatch.setattr(
        collection,
        "read_runs_apart",
        lambda _m, pts, _r, _h, _s: [deepcopy(ifs_payload) for _ in pts],
    )
    monkeypatch.setattr(timezone, "now", lambda: ifs_00 + timedelta(hours=7, minutes=20))
    deliver(Run(Source.IFS, ifs_00))
    held_after = evaluate_held_weather(
        POINT, Mode.PAID, required, cutoff=noon, zone="Europe/Istanbul"
    )
    assert all(status.ready and not status.buyable(noon) for status in held_after.values())


def test_half_run_refused_content_provider_rewrite_412_429_and_withdrawn_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half runs, impossible light, mid-read provider ETag rewrites (412), 429 Retry-After
    and withdrawn repeats are never stored and keep backoff across restarts."""
    entry = _recorded_answer(Model.ECMWF_IFS025, 39.0, 35.0)
    run_at = recorded_run(entry)
    ifs_run = Run(Source.IFS, run_at)
    now = run_at + timedelta(hours=7)
    clock = [now]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    live_point_feed(39.0, 35.0, "Europe/Istanbul", now - DAY)

    # 1. Half run (missing daylight): NOT stored, NOT_READY -> broken_answers=0, retried.
    partial = deepcopy(entry["payload"])
    partial["hourly"]["shortwave_radiation"] = [None] * len(
        partial["hourly"]["shortwave_radiation"]
    )
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [partial])
    deliver(ifs_run)
    assert not HostedRun.objects.exists()
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
    assert (state.broken_answers, state.last_error, state.held_at) == (
        0,
        store_child.NOT_READY,
        None,
    )

    # 2. Refused content (impossible light exceeding beam): NOT stored, backoff grows.
    clock[0] = state.next_ask_at or (clock[0] + MINUTE)
    bad_light = deepcopy(entry["payload"])
    bad_light["hourly"]["shortwave_radiation"] = [5000.0] * len(
        bad_light["hourly"]["shortwave_radiation"]
    )
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [bad_light])
    deliver(ifs_run)
    assert not HostedRun.objects.exists()
    state.refresh_from_db()
    assert state.broken_answers == 1
    assert state.held_at is None

    # 3. Provider rewrite mid-read (ETag changes -> HTTP 412 PreconditionFailed)
    #    over real loopback HTTP + real public_store child -> NOT stored -> succeeds next.
    clock[0] = state.next_ask_at or (clock[0] + 2 * MINUTE)
    raw_store = recorded_store()

    class _RewritingStore(PublicStore):
        def __init__(self, objects: dict[str, StoredObject]) -> None:
            super().__init__(objects)
            self.flips = 0
            self.rewriting = True

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if self.rewriting and request.headers.get("If-Match"):
                self.flips += 1
                return httpx.Response(412, text="<Error><Code>PreconditionFailed</Code></Error>")
            return super().__call__(request)

    rewriting = _RewritingStore(raw_store.objects)
    with served(rewriting) as address:
        monkeypatch.setattr(store_child, "PROGRAM", reader_of(address))
        monkeypatch.setattr(collection, "read_runs_apart", store_child.read_runs_apart)
        deliver(ifs_run)
        assert rewriting.flips >= 1
        assert not HostedRun.objects.exists()

        # 4. HTTP 429 with Retry-After preserved from real child into CentreRunState.road_waits.
        state.refresh_from_db()
        clock[0] = state.next_ask_at or (clock[0] + 4 * MINUTE)

        def _rate_limited(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "300"})

        with served(_rate_limited) as addr_429:
            monkeypatch.setattr(store_child, "PROGRAM", reader_of(addr_429))
            deliver(ifs_run)
        close_old_connections()
        state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
        assert state.road_waits == {Road.AWS.value: (clock[0] + timedelta(seconds=300)).isoformat()}
        assert state.next_ask_at == clock[0] + timedelta(seconds=300)

        # Provider settles after wait expires -> stores cleanly!
        clock[0] = state.next_ask_at
        rewriting.rewriting = False
        monkeypatch.setattr(store_child, "PROGRAM", reader_of(address))
        deliver(ifs_run)
        stored = HostedRun.objects.get(model=Model.ECMWF_IFS025.value, first_hour=run_at)
        assert stored.version == 1

    # 5. Operator withdraws stored run -> same bytes hit withdrawn_repeat (NOT stored, backs off).
    actor = User.objects.create_user(username="ops_wx5")
    HostedRunWithdrawal.objects.create(
        run=stored,
        actor=actor,
        withdrawn_at=clock[0],
        reason="corrupt",
        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
    )
    clock[0] += MINUTE
    good_payload = deepcopy(entry["payload"])
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [good_payload])
    deliver(ifs_run)
    assert HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at).count() == 1
    state.refresh_from_db()
    assert state.last_error == "withdrawn_repeat"
    assert state.broken_answers == 1

    # Provider serves corrected values (different sha256) -> collector stores version=2 cleanly!
    clock[0] = state.next_ask_at or (clock[0] + 2 * MINUTE)
    corrected = deepcopy(entry["payload"])
    corrected["hourly"]["temperature_2m"] = [
        None if v is None else round(float(v) + 0.5, 2)
        for v in corrected["hourly"]["temperature_2m"]
    ]
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [corrected])
    deliver(ifs_run)
    assert list(
        HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at)
        .order_by("version")
        .values_list("version", flat=True)
    ) == [1, 2]


def test_hosted_mail_protection_gfs_skip_store_off_and_crash_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """08:30-08:50 blocks 00 UTC; missing 18 UTC stops at 08:40; GFS 18 skipped when GFS 00 held;
    store off skips all hosted runs; crash mid-read backs off cleanly and next worker succeeds."""
    day = date(2026, 12, 25)
    live_point_feed(
        POINT.latitude, POINT.longitude, "Europe/Istanbul", datetime(2026, 12, 20, tzinfo=UTC)
    )
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    monkeypatch.setattr(collection, "HISTORY_DAYS", 0)

    def _wanted_at(moment: datetime) -> list[Run]:
        found: list[Run] = []
        while r := collection.next_run(moment, without=tuple(x.job for x in found)):
            found.append(r)
        return found

    # 08:35 Istanbul (05:35 UTC): missing IFS 18 may start; AIFS 00 & IFS 00 are blocked!
    before_morning = datetime(2026, 12, 24, 5, 35, tzinfo=UTC)
    found_before = _wanted_at(before_morning)
    assert ifs_runs(day)[0] in found_before
    assert ifs_runs(day)[1] not in found_before
    assert aifs_runs(day)[1] not in found_before

    # 08:40 to 08:50 Istanbul, while the morning's Met Office run is awaited: NO hosted run starts.
    for moment in (
        datetime(2026, 12, 24, 5, 40, tzinfo=UTC),
        datetime(2026, 12, 24, 5, 46, tzinfo=UTC),
        datetime(2026, 12, 24, 5, 49, tzinfo=UTC),
    ):
        assert not any(r.source in HOSTED_MODELS for r in _wanted_at(moment))

    # 08:50 Istanbul (05:50 UTC): IFS 00 & AIFS 00 are now eligible, with that run or without it.
    after_mail = datetime(2026, 12, 24, 5, 50, tzinfo=UTC)
    found_after = _wanted_at(after_mail)
    assert ifs_runs(day)[1] in found_after
    assert aifs_runs(day)[1] in found_after

    # Store off (in_use=False) -> no hosted run is wanted.
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=False)
    assert not any(r.source in HOSTED_MODELS for r in _wanted_at(after_mail))
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=True)

    # GFS 18 is skipped when GFS 00 is already held for that morning.
    gfs_00 = datetime(2026, 12, 24, 0, tzinfo=UTC)
    hold_run(Member.GFS, gfs_00, datetime(2026, 12, 24, 5, 30, tzinfo=UTC))
    assert gfs_evening_run(day) not in _wanted_at(before_morning)

    # Worker crash mid-read (SystemExit) records backoff in DB; after restart next worker stores.
    ifs_00 = ifs_runs(day)[1]
    monkeypatch.setattr(timezone, "now", lambda: after_mail)
    monkeypatch.setattr(collection, "read_runs_apart", MagicMock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        deliver(ifs_00)
    close_old_connections()
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=ifs_00.starts_at)
    assert (state.broken_answers, state.next_ask_at) == (1, after_mail + MINUTE)

    monkeypatch.setattr(timezone, "now", lambda: after_mail + MINUTE)
    payload = _store_payload_for(Model.ECMWF_IFS025, POINT, ifs_00.starts_at)
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [payload])
    deliver(ifs_00)
    assert HostedRun.objects.filter(
        model=Model.ECMWF_IFS025.value, first_hour=ifs_00.starts_at
    ).exists()


def test_hosted_renewals_before_dawn_and_by_day_with_guard_and_exact_replay(
    morning: Morning,
) -> None:
    """18 UTC renews today before dawn; 00 UTC of IFS/AIFS renews today & tomorrow by day;
    lost ICON refuses tomorrow via #531 guard; old & new refresh issues replay to the byte."""
    morning.monkeypatch.setattr(
        update_clock, "ONE_REFERENCE_FROM", datetime(2026, 12, 1, tzinfo=UTC)
    )
    morning_version(morning)
    morning.hold_previous()
    morning.transport(weather)
    morning.cycle(REFERENCE + TICK)
    assert morning.job().status == "succeeded"

    plant = morning.plant
    day_today = TODAY
    day_tomorrow = TOMORROW
    day_after = TOMORROW + DAY

    # 1. Daytime 00 UTC arrival of AIFS & IFS at 09:30 Istanbul (06:30 UTC):
    #    renews BOTH today and tomorrow, NEVER T+2.
    daytime = datetime(2026, 12, 3, 6, 30, tzinfo=UTC)
    aifs_00 = datetime(2026, 12, 3, 0, tzinfo=UTC)
    ifs_00 = datetime(2026, 12, 3, 0, tzinfo=UTC)
    for source, run_at in ((Source.AIFS, aifs_00), (Source.IFS, ifs_00)):
        payload = _store_payload_for(HOSTED_MODELS[source], POINT, run_at, scale=0.98)
        morning.monkeypatch.setattr(
            collection,
            "read_runs_apart",
            lambda _m, pts, _r, _h, _s, p=payload: [deepcopy(p) for _ in pts],
        )
        morning.now = daytime - MINUTE
        deliver(Run(source, run_at))

    # A closed refresh job without check_retry (e.g. superseded/stale) is ignored by attempts().
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=daytime - MINUTE,
        status=SlotStatus.STALE,
        available_at=daytime - MINUTE,
    )
    plans = refresh_plans(REFERENCE, daytime)
    plan = plans[plant.pk]
    assert plan.days[day_today].reason == ""
    assert plan.days[day_tomorrow].reason == ""
    assert plan.days[day_after].sources == set()

    morning.now = daytime
    job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=daytime,
        status=SlotStatus.PENDING,
        available_at=daytime,
    )
    deliver_method_issue(job.pk)
    new_today = MethodIssue.objects.get(
        plant=plant,
        slot_at=daytime,
        target_date=day_today,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
    )
    new_tomorrow = MethodIssue.objects.get(
        plant=plant,
        slot_at=daytime,
        target_date=day_tomorrow,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
    )
    assert new_today.inputs["target_runs"][Member.AIFS025]["initialised_at"] == aifs_00.isoformat()
    assert new_today.inputs["target_runs"][Member.IFS025]["initialised_at"] == ifs_00.isoformat()
    assert (
        new_tomorrow.inputs["target_runs"][Member.AIFS025]["initialised_at"] == aifs_00.isoformat()
    )
    assert new_tomorrow.inputs["target_runs"][Member.IFS025]["initialised_at"] == ifs_00.isoformat()

    # Byte-exact replay of the NEW post-WX5 refresh issue:
    call_new = inputs.recorded_call(new_tomorrow)
    assert inputs.recorded_inputs_match(new_tomorrow, call_new.prepare())

    # 2. Byte-exact replay of an OLD pre-WX5 refresh issue through its pinned weather_ids
    #    (even though 00Z rows exist in HostedRun, replay reads only pinned weather_ids).
    old_slot = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    morning_tomorrow = morning.rows().get(reference_at=REFERENCE, target_date=day_tomorrow)
    old_issue = MethodIssue.objects.get(pk=morning_tomorrow.pk)
    old_issue.pk = None
    old_issue.slot_at = old_slot
    old_issue.reference_at = old_slot
    old_issue.issued_at = old_slot
    old_issue.save()
    call_old = inputs.recorded_call(old_issue)
    replayed_old = call_old.prepare()
    assert inputs.recorded_inputs_match(old_issue, replayed_old)
    assert (
        replayed_old.target_runs[day_tomorrow.isoformat()][Member.IFS025]["initialised_at"]
        == GATE_IFS.isoformat()
    )
    assert (
        replayed_old.target_runs[day_tomorrow.isoformat()][Member.AIFS025]["initialised_at"]
        == GATE_AIFS.isoformat()
    )

    # 3. #531 guard: when ICON or correction is lost while IFS 00 & AIFS 00 arrive for tomorrow,
    #    publish-time newer_for_day refuses with reason="knows_less".
    without_icon = {
        Member.IFS025.value: RefreshRun(ifs_00, 1, daytime),
        Member.AIFS025.value: RefreshRun(aifs_00, 1, daytime),
        Member.GFS.value: RefreshRun(GATE_GFS, 1, REFERENCE),
    }
    calc_base = {**morning_tomorrow.inputs, "capacity_id": morning_tomorrow.capacity_id}
    shown_tomorrow = Shown(morning_tomorrow.reference_at, calc_base)
    guarded_source = newer_for_day(
        day_tomorrow,
        day_tomorrow,
        shown_tomorrow,
        without_icon,
        morning_tomorrow.inputs["meter_state"],
        calculated=calc_base,
    )
    assert guarded_source.reason == "knows_less"
    all_four = {
        **without_icon,
        Member.ICON_GLOBAL.value: RefreshRun(GATE_ICON, 1, REFERENCE),
    }
    guarded_correction = newer_for_day(
        day_tomorrow,
        day_tomorrow,
        Shown(morning_tomorrow.reference_at, {**calc_base, "calculation": {"corrected": True}}),
        all_four,
        morning_tomorrow.inputs["meter_state"],
        calculated={**calc_base, "calculation": {"corrected": False}},
    )
    assert guarded_correction.reason == "knows_less"

    # 4. Pre-dawn 18 UTC arrival of IFS, AIFS and GFS at 04:20 Istanbul (01:20 UTC on Dec 4):
    #    renews today (Dec 4) ONLY, never tomorrow (Dec 5).
    dawn = datetime(2026, 12, 4, 1, 20, tzinfo=UTC)
    run_18 = datetime(2026, 12, 3, 18, tzinfo=UTC)
    for source in (Source.IFS, Source.AIFS, Source.GFS):
        payload = _store_payload_for(HOSTED_MODELS[source], POINT, run_18, scale=0.96)
        morning.monkeypatch.setattr(
            collection,
            "read_runs_apart",
            lambda _m, pts, _r, _h, _s, p=payload: [deepcopy(p) for _ in pts],
        )
        morning.now = dawn - MINUTE
        deliver(Run(source, run_18))

    dawn_plans = refresh_plans(REFERENCE, dawn)
    dawn_plan = dawn_plans[plant.pk]
    assert list(dawn_plan.days) == [day_tomorrow]
    assert dawn_plan.days[day_tomorrow].reason == ""

    morning.now = dawn
    dawn_job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=dawn,
        status=SlotStatus.PENDING,
        available_at=dawn,
    )
    deliver_method_issue(dawn_job.pk)
    dawn_issue = MethodIssue.objects.get(
        plant=plant,
        slot_at=dawn,
        target_date=day_tomorrow,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
    )
    for member in (Member.IFS025, Member.AIFS025, Member.GFS):
        assert dawn_issue.inputs["target_runs"][member]["initialised_at"] == run_18.isoformat()
    # Replay of the pre-dawn issue also matches to the byte!
    call_dawn = inputs.recorded_call(dawn_issue)
    assert inputs.recorded_inputs_match(dawn_issue, call_dawn.prepare())


def test_hosted_edge_cases_partial_upgrade_dedup_road_wait_and_two_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial stored HostedRun triggers v2 upgrade; equal store returns held; paused road wait,
    wrong batch length, past/covered skips and back-to-back workers stay safe."""
    from pyracast.hosted_weather.rows import SeriesMismatchError
    from pyracast.hosted_weather.store import store_named_run

    # 1. Seed a partial HostedRun (missing one daylight hour) -> collector sees point uncovered
    #    and upgrades it cleanly to version=2 once the complete store answer arrives.
    run_at = datetime(2026, 12, 2, 18, tzinfo=UTC)
    ifs_run = Run(Source.IFS, run_at)
    now = run_at + timedelta(hours=7)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    live_point_feed(POINT.latitude, POINT.longitude, "Europe/Istanbul", now - DAY)

    hold_run(Member.IFS025, run_at, now - MINUTE, missing=12)
    assert collection.next_run(now) == ifs_run

    # Wrong batch length from store child -> invalid_provider_schema with backoff.
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [])
    deliver(ifs_run)
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
    assert state.last_error == "invalid_provider_schema"

    # Paused AWS road_waits -> _read_hosted skips store I/O without calling read_runs_apart.
    called = 0

    def _count(*_a: object) -> list[dict[str, object]]:
        nonlocal called
        called += 1
        return [_store_payload_for(Model.ECMWF_IFS025, POINT, run_at)]

    CentreRunState.objects.filter(pk=state.pk).update(
        next_ask_at=now - MINUTE,
        road_waits={Road.AWS.value: (now + 10 * MINUTE).isoformat()},
    )
    monkeypatch.setattr(collection, "read_runs_apart", _count)
    deliver(ifs_run)
    assert called == 0

    # Once road wait clears: first worker stores v2; second back-to-back worker does 0 store calls.
    CentreRunState.objects.filter(pk=state.pk).update(next_ask_at=now - MINUTE, road_waits={})
    deliver(ifs_run)
    deliver(ifs_run)
    assert called == 1
    assert list(
        HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at)
        .order_by("version")
        .values_list("version", flat=True)
    ) == [1, 2]

    # Already-covered run & past hosted run return None from _prepare_primary_work.
    assert collection._prepare_primary_work(ifs_run, now) is None
    assert collection._prepare_primary_work(ifs_run, now + 2 * DAY) is None

    # store_named_run deduplicates identical answer ("held") and rejects missing run_time / point.
    window = HourWindow(run_at, run_at + 3 * DAY)
    item = HistoryItem(Model.ECMWF_IFS025, "single_run", run_at, window)
    payload = _store_payload_for(Model.ECMWF_IFS025, POINT, run_at)
    series = fetch_from_files(
        lambda *_a: payload,
        Access(key="", production=True).by(OpenMeteoRoad.STORE),
        Model.ECMWF_IFS025,
        POINT,
        run_at,
        window,
        now=lambda: now,
    )
    assert store_named_run(item, series, POINT, clock=lambda: now) == "held"
    with pytest.raises(SeriesMismatchError):
        store_named_run(HistoryItem(Model.ECMWF_IFS025, "fixed_24h", None, window), series, POINT)
    with pytest.raises(SeriesMismatchError):
        store_named_run(item, series, Point(40.0, 36.0))

    # 6. held_named_runs empty-argument guards and child-process 429 + Retry-After propagation.
    from pyracast.hosted_weather.selection import held_named_runs
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.public_store.child import read_runs_apart

    assert held_named_runs((), [POINT], now) == {}
    assert held_named_runs(((Model.ECMWF_IFS025, run_at),), (), now) == {}
    with served(lambda _req: httpx.Response(429, headers={"Retry-After": "120"})) as address:
        monkeypatch.setattr(store_child, "PROGRAM", reader_of(address))
        with pytest.raises(OpenMeteoError) as raised:
            read_runs_apart(Model.ECMWF_IFS025, (POINT,), run_at, 73, 15.0)
    assert (raised.value.status_code, raised.value.retry_after_seconds) == (429, 120)

    # 7. Store disabled -> _prepare_primary_work returns None; mid-flight claim -> busy backoff;
    #    exhausted turn budget breaks cleanly before the batch read.
    gfs_run = Run(Source.GFS, run_at)
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=False)
    deliver(gfs_run)
    assert not HostedRun.objects.filter(model=Model.GFS_GLOBAL.value, first_hour=run_at).exists()
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(in_use=True)

    gfs_payload = _store_payload_for(Model.GFS_GLOBAL, POINT, run_at)
    gfs_item = HistoryItem(Model.GFS_GLOBAL, "single_run", run_at, window)

    def _arm_mid_flight(*_a: object) -> list[dict[str, object]]:
        from django.db import transaction

        from pyracast.hosted_weather.models import AttemptStatus

        with transaction.atomic():
            rec = lock_item(POINT, Mode.PAID, gfs_item)
            att = reserve_attempt(
                rec,
                1,
                now,
                purpose=AttemptPurpose.INITIAL,
                opportunity=now,
                month=date(2026, 12, 1),
            )
            att.status = AttemptStatus.ARMED
            att.armed_at = now
            att.claim_expires_at = now + timedelta(minutes=2)
            att.save(update_fields=("status", "armed_at", "claim_expires_at"))
            rec.active_claim_expires_at = att.claim_expires_at
            rec.save(update_fields=("active_claim_expires_at",))
        return [deepcopy(gfs_payload)]

    monkeypatch.setattr(collection, "read_runs_apart", _arm_mid_flight)
    deliver(gfs_run)
    assert not HostedRun.objects.filter(model=Model.GFS_GLOBAL.value, first_hour=run_at).exists()
    gfs_state = CentreRunState.objects.get(source=Source.GFS, starts_at=run_at)
    assert gfs_state.next_ask_at == now + timedelta(seconds=15)

    # Exhausted turn budget inside _read_hosted breaks cleanly before calling read_runs_apart.
    aifs_run = Run(Source.AIFS, run_at)
    monkeypatch.setattr(
        collection,
        "read_runs_apart",
        lambda *_a: pytest.fail("must break when left < LEAST_SECONDS"),
    )
    assert (
        collection._read_hosted(
            aifs_run, [(POINT.latitude, POINT.longitude)], now, 5.0, collection._Attempt(0, {}, {})
        )
        is False
    )


def test_met_office_dispatch_never_touches_locked_hosted_table_at_0846(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 1: at 08:46 Istanbul (05:46 UTC), an ACCESS EXCLUSIVE lock on
    hosted_weather_hostedrunavailability cannot block Met Office dispatch."""
    from time import monotonic

    from pyracast.weather_centres.runs import morning_run
    from tests.support.refused_tables import locked

    at = datetime(2026, 12, 24, 5, 46, tzinfo=UTC)
    day = date(2026, 12, 25)
    monkeypatch.setattr(timezone, "now", lambda: at)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    live_point_feed(POINT.latitude, POINT.longitude, "Europe/Istanbul", at - DAY)

    actor = MagicMock()
    with locked("hosted_weather_hostedrunavailability"):
        started = monotonic()
        sent = collection.dispatch_centre_run(actor, now=at)
        elapsed_ms = (monotonic() - started) * 1000
        assert collection.next_run(at, past_only=True) is None

    assert sent == 1
    assert Run.of_job(actor.send.call_args.args[0]) == morning_run(day)
    assert elapsed_ms < 500.0


def test_collector_shares_active_item_claims_and_enforces_competing_answer_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 2: an armed history/morning claim prevents concurrent collector reads and storage;
    a late expired attempt cannot overwrite a collector-stored v1 with conflicting values."""
    from django.db import transaction

    from pyracast.hosted_weather.models import AttemptStatus
    from pyracast.hosted_weather.store import store_named_run

    run_at = datetime(2026, 12, 3, 0, tzinfo=UTC)
    ifs_00 = Run(Source.IFS, run_at)
    now = datetime(2026, 12, 3, 7, 30, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    live_point_feed(POINT.latitude, POINT.longitude, "Europe/Istanbul", now - DAY)

    window = HourWindow(run_at, run_at + 3 * DAY)
    item = HistoryItem(Model.ECMWF_IFS025, "single_run", run_at, window)
    payload_a = _store_payload_for(Model.ECMWF_IFS025, POINT, run_at, scale=1.0)
    payload_b = _store_payload_for(Model.ECMWF_IFS025, POINT, run_at, scale=0.92)
    access = Access(key="", production=True).by(OpenMeteoRoad.STORE)

    with transaction.atomic():
        recheck = lock_item(POINT, Mode.PAID, item)
        attempt = reserve_attempt(
            recheck,
            1,
            now,
            purpose=AttemptPurpose.INITIAL,
            opportunity=now,
            month=date(2026, 12, 1),
        )
        attempt.status = AttemptStatus.ARMED
        attempt.armed_at = now
        attempt.claim_expires_at = now + timedelta(minutes=2)
        attempt.save(update_fields=("status", "armed_at", "claim_expires_at"))
        recheck.active_claim_expires_at = attempt.claim_expires_at
        recheck.save(update_fields=("active_claim_expires_at",))

    # 1. Collector skips the busy point without touching the store and defers until claim expiry.
    store_calls = 0

    def _read(*_a: object) -> list[dict[str, object]]:
        nonlocal store_calls
        store_calls += 1
        return [deepcopy(payload_a)]

    monkeypatch.setattr(collection, "read_runs_apart", _read)
    deliver(ifs_00)
    assert store_calls == 0
    assert not HostedRun.objects.exists()
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
    assert state.next_ask_at == attempt.claim_expires_at

    # 2. Direct store_named_run under an active claim also returns "busy".
    series_a = fetch_from_files(
        lambda *_a: deepcopy(payload_a), access, item.model, POINT, run_at, window, now=lambda: now
    )
    assert store_named_run(item, series_a, POINT, clock=lambda: now) == "busy"

    # 3. Once the history claim expires in flight, collector stores v1; the late conflicting
    #    history answer is withheld instead of overwriting as v2.
    expired_at = attempt.claim_expires_at + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: expired_at)
    attempt.status = AttemptStatus.EXPIRED_IN_FLIGHT
    attempt.save(update_fields=("status",))
    CentreRunState.objects.filter(pk=state.pk).update(next_ask_at=expired_at - MINUTE)
    deliver(ifs_00)
    assert store_calls == 1
    v1 = HostedRun.objects.get(model=Model.ECMWF_IFS025.value, first_hour=run_at)
    assert v1.version == 1

    series_b = fetch_from_files(
        lambda *_a: deepcopy(payload_b),
        access,
        item.model,
        POINT,
        run_at,
        window,
        now=lambda: expired_at,
    )
    with transaction.atomic():
        admitted = admit_answer(attempt, series_b, lambda: expired_at)
    assert admitted is None
    assert attempt.quality_decision == QualityDecision.WITHHELD_CONFLICT
    assert HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at).count() == 1

    # 4. Direct store_named_run with conflicting values over complete v1 returns "conflict".
    assert store_named_run(item, series_b, POINT, clock=lambda: expired_at) == "conflict"
    assert HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at).count() == 1


def test_failed_availability_publication_backs_off_and_retries_locally_without_s3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: failed availability publication never loops tightly or sets held_at; subsequent
    attempts back off and publish locally without re-reading S3."""
    from django.db import DatabaseError

    from pyracast.hosted_weather import store as hosted_store
    from pyracast.hosted_weather.models import HostedRunAvailability

    run_at = datetime(2026, 12, 2, 18, tzinfo=UTC)
    ifs_18 = Run(Source.IFS, run_at)
    clock = [run_at + timedelta(hours=7)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    live_point_feed(POINT.latitude, POINT.longitude, "Europe/Istanbul", clock[0] - DAY)

    payload = _store_payload_for(Model.ECMWF_IFS025, POINT, run_at)
    s3_calls = 0

    def _read(*_a: object) -> list[dict[str, object]]:
        nonlocal s3_calls
        s3_calls += 1
        return [deepcopy(payload)]

    real_publish = hosted_store.publish_availability
    fail_publish = True

    def _flaky_publish(run_id: int, *, clock: object = None) -> bool:
        if fail_publish:
            raise DatabaseError("availability table locked")
        return real_publish(run_id, clock=clock)  # type: ignore[arg-type]

    monkeypatch.setattr(collection, "read_runs_apart", _read)
    monkeypatch.setattr(hosted_store, "publish_availability", _flaky_publish)
    monkeypatch.setattr(collection, "publish_availability", _flaky_publish)

    # Delivery 1: stores HostedRun + Evidence, availability fails -> backed off, NOT held.
    deliver(ifs_18)
    assert s3_calls == 1
    assert HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at).exists()
    assert not HostedRunAvailability.objects.exists()
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_at)
    assert (state.broken_answers, state.held_at, state.last_error) == (
        1,
        None,
        "availability_not_published",
    )
    assert state.next_ask_at == clock[0] + MINUTE
    # Immediate re-dispatch never re-queues ifs_18 (no tight loop).
    actor = MagicMock()
    for _ in range(10):
        if collection.dispatch_centre_run(actor, now=clock[0]) == 0:
            break
    assert all(Run.of_job(call.args[0]) != ifs_18 for call in actor.send.call_args_list)

    # Delivery 2 at +1m (still locked): retries publication locally with ZERO S3 calls.
    clock[0] = state.next_ask_at
    deliver(ifs_18)
    assert s3_calls == 1
    state.refresh_from_db()
    assert (state.broken_answers, state.held_at) == (2, None)
    assert state.next_ask_at == clock[0] + 2 * MINUTE

    # Lock clears -> Delivery 3 publishes locally with ZERO S3 calls and marks held!
    fail_publish = False
    clock[0] = state.next_ask_at
    deliver(ifs_18)
    assert s3_calls == 1
    assert HostedRunAvailability.objects.count() == 1
    state.refresh_from_db()
    assert (state.broken_answers, state.held_at, state.last_error) == (0, clock[0], "")


def test_refused_or_withdrawn_point_never_blocks_healthy_points_in_same_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 4: one bad light or withdrawn_repeat point does not block healthy plants."""
    run_at = datetime(2026, 12, 2, 18, tzinfo=UTC)
    ifs_18 = Run(Source.IFS, run_at)
    now = run_at + timedelta(hours=7)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    point_a = Point(38.0, 34.0)
    point_b = Point(39.0, 35.0)
    live_point_feed(point_a.latitude, point_a.longitude, "Europe/Istanbul", now - DAY)
    live_point_feed(point_b.latitude, point_b.longitude, "Europe/Istanbul", now - DAY)

    good_a = _store_payload_for(Model.ECMWF_IFS025, point_a, run_at)
    bad_b = _store_payload_for(Model.ECMWF_IFS025, point_b, run_at)
    bad_b_hourly = bad_b["hourly"]
    assert isinstance(bad_b_hourly, dict)
    bad_b_hourly["shortwave_radiation"] = [5000.0] * len(bad_b_hourly["shortwave_radiation"])

    # 1. Valid point A followed by impossible-light point B -> A is stored, B is not.
    monkeypatch.setattr(
        collection, "read_runs_apart", lambda *_a: [deepcopy(good_a), deepcopy(bad_b)]
    )
    deliver(ifs_18)
    row_a = HostedRun.objects.get(
        latitude=38, longitude=34, model=Model.ECMWF_IFS025.value, first_hour=run_at
    )
    assert not HostedRun.objects.filter(
        latitude=39, longitude=35, model=Model.ECMWF_IFS025.value, first_hour=run_at
    ).exists()

    # 2. Withdraw point A so point A hits withdrawn_repeat; point B now returns valid weather ->
    #    point B is stored cleanly on the very first attempt despite point A's withdrawn_repeat!
    actor = User.objects.create_user(username="ops_f4")
    HostedRunWithdrawal.objects.create(
        run=row_a,
        actor=actor,
        withdrawn_at=now,
        reason="bad",
        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
    )
    good_b = _store_payload_for(Model.ECMWF_IFS025, point_b, run_at)
    CentreRunState.objects.filter(source=Source.IFS, starts_at=run_at).update(
        next_ask_at=now - MINUTE
    )
    monkeypatch.setattr(
        collection, "read_runs_apart", lambda *_a: [deepcopy(good_a), deepcopy(good_b)]
    )
    deliver(ifs_18)
    assert HostedRun.objects.filter(
        latitude=39, longitude=35, model=Model.ECMWF_IFS025.value, first_hour=run_at
    ).exists()
    assert (
        HostedRun.objects.filter(
            latitude=38, longitude=34, model=Model.ECMWF_IFS025.value, first_hour=run_at
        ).count()
        == 1
    )


def test_store_503_scopes_wait_to_store_and_allows_free_history_fallback(
    scenario: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5: a store HTTP 503 with Retry-After pauses Road.STORE without setting
    item.retry_after_until, so history falls back to Road.FREE immediately."""
    from pyracast.hosted_weather.models import HostedRunRecheck
    from pyracast.openmeteo.client import OpenMeteoError

    run_at = midnight(ENTRY_START)
    load = new_load(scenario, missing_keys(scenario, {WeatherKey(Model.ECMWF_IFS025, run_at)}))
    WeatherService.objects.filter(mode=OpenMeteoRoad.PAID.value).update(in_use=False)
    store_calls = 0

    def _fail_503(*_a: object) -> dict[str, Any]:
        nonlocal store_calls
        store_calls += 1
        raise OpenMeteoError(
            "provider_request_failed",
            retryable=True,
            status_code=503,
            retry_after_seconds=600,
        )

    read_by_one_reader(monkeypatch, _fail_503)
    scenario.answer = weather_answer
    scenario.slice(load.pk)
    load.refresh_from_db()

    assert store_calls == 1
    assert len(scenario.requests) == 1
    assert not scenario.requests[0][1].url.host.startswith("customer-")
    recheck = HostedRunRecheck.objects.get(model=Model.ECMWF_IFS025.value, first_hour=run_at)
    assert recheck.retry_after_until is None
    store_service = WeatherService.objects.get(mode=OpenMeteoRoad.STORE.value)
    assert store_service.rate_limited_until == scenario.clock.now + timedelta(seconds=600)
    free_service = WeatherService.objects.get(mode=OpenMeteoRoad.FREE.value)
    assert free_service.rate_limited_until is None
    assert HostedRun.objects.filter(model=Model.ECMWF_IFS025.value, first_hour=run_at).exists()


def test_store_429_wait_survives_handoff_to_morning_and_wins_across_batch(
    morning: Morning,
) -> None:
    """Finding 6: a 429 wait at 08:35 survives the handoff to 08:40 morning (allowing free road),
    and a failed point 1 never hides point 2's 20-minute 429 wait."""
    morning_version(morning)
    WeatherService.objects.filter(mode=OpenMeteoRoad.PAID.value).update(in_use=False)
    weather_roads(morning, weather, free=weather)

    # 1. Collector hits 429 Retry-After=1200 at 08:35 Istanbul (05:35 UTC) on IFS 18 ->
    #    sets store rate_limited_until = 05:55 UTC. At 08:40 morning skips store and uses free!
    at_0835 = REFERENCE - timedelta(minutes=5)
    morning.now = at_0835
    morning.monkeypatch.setattr(
        collection,
        "read_runs_apart",
        lambda *_a: [
            {
                "failure": "provider_request_failed",
                "status_code": 429,
                "retry_after_seconds": 1200,
            }
        ],
    )
    deliver(Run(Source.IFS, GATE_IFS))
    assert WeatherService.objects.get(mode=OpenMeteoRoad.STORE.value).rate_limited_until == (
        at_0835 + timedelta(seconds=1200)
    )
    # Direct delivery during a shared store wait skips S3 reads without clearing the wait.
    CentreRunState.objects.filter(source=Source.IFS, starts_at=GATE_IFS).update(
        next_ask_at=at_0835 - MINUTE
    )
    store_calls = 0

    def _unexpected_read(*_a: object) -> list[dict[str, object]]:
        nonlocal store_calls
        store_calls += 1
        return []

    morning.monkeypatch.setattr(collection, "read_runs_apart", _unexpected_read)
    deliver(Run(Source.IFS, GATE_IFS))
    assert store_calls == 0

    morning.received.clear()
    morning.cycle(REFERENCE + TICK)
    assert morning.job().status == "succeeded"
    assert all(road != "store" for road, _ in asked(morning))
    assert any(road == "free" for road, _ in asked(morning))

    # 2. Failed point 1 followed by 20-minute 429 on point 2 preserves the full 20-minute wait.
    point_2 = Point(38.0, 34.0)
    live_point_feed(point_2.latitude, point_2.longitude, "Europe/Istanbul", at_0835 - DAY)
    WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value).update(rate_limited_until=None)
    run_00 = Run(Source.IFS, datetime(2026, 12, 3, 0, tzinfo=UTC))
    at_1000 = datetime(2026, 12, 3, 7, 0, tzinfo=UTC)
    morning.now = at_1000
    morning.monkeypatch.setattr(
        collection,
        "read_runs_apart",
        lambda *_a: [
            {"failure": "provider_request_failed"},
            {
                "failure": "provider_request_failed",
                "status_code": 429,
                "retry_after_seconds": 1200,
            },
        ],
    )
    deliver(run_00)
    state = CentreRunState.objects.get(source=Source.IFS, starts_at=run_00.starts_at)
    assert state.next_ask_at == at_1000 + timedelta(seconds=1200)


def test_morning_store_batch_skips_points_already_covered_overnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 9: when two points wait at 08:40 and one already holds IFS 18 overnight,
    read_waiting_run asks the store only for the missing point."""
    from pyracast.method_forecasts import morning_store
    from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities

    point_missing = Point(39.0, 35.0)
    point_held = Point(38.0, 34.0)
    open_point_feed(
        point_missing.latitude, point_missing.longitude, "Europe/Istanbul", REFERENCE - DAY
    )
    live_point_feed(point_held.latitude, point_held.longitude, "Europe/Istanbul", REFERENCE - DAY)

    # Pre-store IFS 18 for point_held ONLY.
    payload_held = _store_payload_for(Model.ECMWF_IFS025, point_held, GATE_IFS)
    monkeypatch.setattr(timezone, "now", lambda: GATE_IFS + timedelta(hours=7))
    monkeypatch.setattr(collection, "read_runs_apart", lambda *_a: [deepcopy(payload_held)])
    deliver(Run(Source.IFS, GATE_IFS))

    # Open pending MorningOpportunities for both points at REFERENCE.
    at_morning = REFERENCE + TICK
    monkeypatch.setattr(timezone, "now", lambda: at_morning)
    schedule_morning_opportunities(at_morning)

    requested_points: list[tuple[Point, ...]] = []
    payload_missing = _store_payload_for(Model.ECMWF_IFS025, point_missing, GATE_IFS)

    def _capture_batch(
        _model: Model, pts: tuple[Point, ...], _run: datetime, _hours: int, _secs: float
    ) -> list[dict[str, object]]:
        requested_points.append(tuple(pts))
        return [deepcopy(payload_missing) for _ in pts]

    monkeypatch.setattr(morning_store, "read_runs_apart", _capture_batch)
    morning_store.read_waiting_run(
        Model.ECMWF_IFS025,
        point_missing,
        GATE_IFS,
        73,
        lambda: 60.0,
        reference=REFERENCE,
        check=REFERENCE,
        now=lambda: at_morning,
    )
    assert requested_points == [(point_missing,)]


def test_hosted_00_utc_cutoff_follows_daylight_plan_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 10: missing IFS 00 follows the existing daylight plan deadline (16:30 Istanbul on
    3 Dec at 39N, 35E) instead of a fixed 20:00 Istanbul cutoff."""
    day = date(2026, 12, 3)
    ifs_00 = ifs_runs(day + DAY)[1]
    live_point_feed(39.0, 35.0, "Europe/Istanbul", datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    monkeypatch.setattr(collection, "HISTORY_DAYS", 0)

    # On 3 Dec at (39.0, 35.0), _last_plan_gate is 13:30 UTC (16:30 Istanbul).
    gate_at = collection._last_plan_gate((39.0, 35.0), day)
    assert gate_at == datetime(2026, 12, 3, 13, 30, tzinfo=UTC)

    # 16:29 Istanbul (13:29 UTC): IFS 00 is still eligible.
    before_gate = gate_at - MINUTE
    found_before: list[Run] = []
    while r := collection.next_run(before_gate, without=tuple(x.job for x in found_before)):
        found_before.append(r)
    assert ifs_00 in found_before

    # 16:30 Istanbul (13:30 UTC) and 19:45 Istanbul (16:45 UTC): IFS 00 is no longer eligible.
    for after_gate in (gate_at, datetime(2026, 12, 3, 16, 45, tzinfo=UTC)):
        found_after: list[Run] = []
        while r := collection.next_run(after_gate, without=tuple(x.job for x in found_after)):
            found_after.append(r)
        assert ifs_00 not in found_after
        assert collection._prepare_primary_work(ifs_00, after_gate) is None


@pytest.mark.parametrize("stopped", [True, False])
def test_public_store_dispatch_and_availability_without_history(
    monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    now = datetime(2026, 12, 24, 1, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = live_plant(39.0049996, 35.005)
    live_plant(39.005, 35.005)
    if stopped:
        weather_feed(plant, status="stopped")
    run = ifs_runs(now.date() + DAY)[0]
    point = Point(39.01, 35.01)
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    actor.send.assert_called_once_with(run.job)
    requested = []

    def store(
        model: Model, points: list[Point], at: datetime, hours: int, seconds: float
    ) -> list[dict[str, object]]:
        requested.append((model, points, at, hours))
        return [_store_payload_for(model, point, at)]

    monkeypatch.setattr(collection, "read_runs_apart", store)
    deliver(run)
    model = Model.ECMWF_IFS025
    assert requested == [(model, [point], run.starts_at, 73)]
    row = HostedRun.objects.get()
    assert row.mode == Mode.PAID
    assert row.availability.available_at == now
    assert held_named_runs([(model, run.starts_at)], [point], now) == {
        (model, run.starts_at): {point: row.pk}
    }
    assert all(due.live for due in collection._due_runs_with_mode(now))
    assert list(WeatherFeed.objects.values_list("status", flat=True)) == (
        ["stopped"] if stopped else []
    )
    assert not WeatherReceipt.objects.exists()
