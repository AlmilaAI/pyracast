import re
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, WeatherPurchaseAttempt
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts.assemble import (
    ZERO_HISTORY_THRESHOLDS,
    assemble_with_weather,
    history_digest,
)
from pyracast.method_forecasts.fetching import Fetches
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite, history_refusal, prepare, read_weather
from pyracast.method_forecasts.issue import HISTORY_THRESHOLDS
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.concurrency import behind_open_transaction
from tests.support.hosted_weather import POINT
from tests.support.method_issues import capacity_of
from tests.support.morning import (
    AFTER,
    DAY,
    GATE_ICON,
    ICON,
    REFERENCE,
    TICK,
    TOMORROW,
    Morning,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import body
from tests.support.retrospective import held_run
from tests.support.weather_loads import weather_answer

pytestmark = pytest.mark.django_db(transaction=True)


def _site(morning: Morning) -> WeatherSite:
    return past_weather_site(
        morning.plant, morning.facts, capacity_of(morning.plant), REFERENCE, Mode.PAID, "net_export"
    )


def _fetches(site: WeatherSite) -> Fetches:
    return Fetches(
        configured_access(),
        site.point,
        site.plant.timezone,
        site.slot,
        site.slot,
        None,
        lambda: 0,
        lease_deadline=lambda: timezone.now() + DAY,
        clock=timezone.now,
        wait=lambda _: None,
        read_store=lambda *_: pytest.fail("The paid road serves this check"),
    )


@pytest.mark.usefixtures("paid_road_only")
def test_morning_records_a_missing_run_and_defers_history(morning: Morning) -> None:
    morning.now = datetime(2020, 1, 1, 5, 40, tzinfo=UTC)
    morning.transport(lambda _: httpx.Response(400, content=body("run-unavailable-icon_global")))
    fetches = _fetches(replace(_site(morning), slot=morning.now))
    (check,) = fetches._member(ICON, gate_run(ICON, morning.now), (morning.now.date() + DAY,))

    assert len(morning.received) == 1
    assert check.requested
    assert check.outcome == "refused_400"
    assert fetches.outcomes == {"icon_global/2020-01-01T00:00:00+00:00": "provider_run_unavailable"}
    attempt = WeatherPurchaseAttempt.objects.get()
    assert (attempt.buyer, attempt.outcome) == ("morning", "verified_absence")
    assert attempt.item.cause == "young_deferral"
    assert attempt.item.due_at == datetime(2020, 1, 2, 5, tzinfo=UTC)


def _store(
    morning: Morning,
    run: datetime,
    *,
    point: Point = POINT,
    version: int = 1,
    gaps: range = range(0),
    fixed: bool = False,
    advance: bool = False,
) -> int:
    item = HistoryItem(
        Model.ICON_GLOBAL,
        "fixed_24h" if fixed else "single_run",
        None if fixed else run,
        HourWindow(run, run + (DAY if fixed else 3 * DAY)),
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if advance:
            morning.now += 2 * TICK
        data = weather_answer(request).json()
        for name, values in data["hourly"].items():
            if name.startswith("direct_normal"):
                for index in gaps:
                    values[index + int(not fixed)] = None
        return httpx.Response(200, json=data)

    series = fetch_history_item(
        item,
        configured_access(),
        point,
        now=lambda: morning.now,
        transport=httpx.MockTransport(reply),
    )
    assert store_series(item, series, point, version=version) == "stored"
    return HostedRun.objects.get(first_hour=run, version=version).pk


@pytest.mark.parametrize("reverse", [False, True])
def test_morning_uses_whole_versions_per_day_and_keeps_fixed_gaps(
    morning: Morning, reverse: bool
) -> None:
    site = _site(morning)
    morning.now -= TICK
    fixed = GATE_ICON - 4 * DAY
    _store(morning, fixed, fixed=True, gaps=range(9, 10))
    _store(morning, fixed + DAY, fixed=True, gaps=range(24))
    a, b = (33, 57) if reverse else (57, 33)
    ids = [
        _store(morning, GATE_ICON, version=1, gaps=range(a, a + 1)),
        _store(morning, GATE_ICON, version=2, gaps=range(b, b + 1)),
    ]
    morning.now = REFERENCE
    checks = _fetches(site)._member(ICON, gate_run(ICON, site.slot), (TOMORROW, AFTER))
    assert morning.received == []
    assert [check.version for check in checks] == ([2, 1] if reverse else [1, 2])
    prepared = prepare(site, REFERENCE, {})
    targets = [prepared.target_runs[day.isoformat()][ICON.value]["id"] for day in (TOMORROW, AFTER)]
    assert targets == (ids[::-1] if reverse else ids)
    full, chosen = assemble_with_weather(
        site.plant,
        REFERENCE,
        site.facts.history_from,
        map(read_weather, HostedRun.objects.all()),
        (),
        as_of=REFERENCE,
    )
    assert [row.id for _, row in chosen] == targets
    assert prepared.inputs.history == full.history
    assert prepared.manifest["history_sha256"] == history_digest(full.history)
    assert {run.day for run in full.history if run.kind == "fixed_24h"} == {
        (fixed + i * DAY).date() for i in range(3)
    }


def test_split_day_needs_one_repair_without_splicing_hours(morning: Morning) -> None:
    site = _site(morning)
    morning.now -= TICK
    _store(morning, GATE_ICON, gaps=range(24, 34))
    _store(morning, GATE_ICON, version=2, gaps=range(34, 43))
    morning.now = REFERENCE
    assert prepare(site, REFERENCE, {}).target_runs[TOMORROW.isoformat()] == {}
    _fetches(site)._member(ICON, gate_run(ICON, site.slot), (TOMORROW,))
    assert len(morning.received) == 1
    assert (
        HostedRun.objects.get(version=3).pk
        == prepare(site, REFERENCE, {}).target_runs[TOMORROW.isoformat()][ICON.value]["id"]
    )


def test_shared_repair_ignores_a_private_sunrise_gap(morning: Morning) -> None:
    slot = datetime(2026, 10, 25, 5, 40, tzinfo=UTC)
    morning.now = slot - TICK
    _store(morning, slot.replace(hour=0, minute=0), point=Point(39, 34.93), gaps=range(3, 4))
    morning.now = slot
    base = _site(morning)
    for longitude, usable in ((34.9251, True), (34.9349, False)):
        site = replace(base, slot=slot, plant=replace(base.plant, site=Site(39, longitude, 1000)))
        assert bool(prepare(site, slot, {}, target_days=(slot.date(),)).inputs.runs) == usable
        _fetches(site)._member(ICON, gate_run(ICON, site.slot), (slot.date(),))
        assert morning.received == []


def test_exchange_and_open_transaction_cannot_backdate_a_snapshot(morning: Morning) -> None:
    site = _site(morning)
    morning.now = REFERENCE - TICK

    def while_open() -> list[int]:
        result = prepare(site, morning.now, {})
        morning.now += TICK
        assert result.manifest["weather_ids"] == []
        return []

    key, pins = behind_open_transaction(
        lambda: _store(morning, GATE_ICON, advance=True), while_open, expect_waiter="returns"
    )
    assert prepare(site, morning.now, {}).manifest["weather_ids"] == [key]
    assert prepare(site, morning.now, {}, weather_ids=pins).manifest["weather_ids"] == []
    retrospective = prepare(site, REFERENCE, {}, meter_known_by=REFERENCE, target_days=(TOMORROW,))
    assert retrospective.manifest["weather_ids"] == []
    assert prepare(site, REFERENCE, {}).manifest["weather_ids"] == []
    assert prepare(site, REFERENCE + TICK, {}).manifest["weather_ids"] == []


def test_preflight_keeps_an_empty_weather_snapshot_after_history_arrives(morning: Morning) -> None:
    morning.now = REFERENCE - TICK
    morning.meter_day(REFERENCE.date() - 4 * DAY)
    site = _site(morning)
    morning.now = REFERENCE
    pins = prepare(site, REFERENCE, {}).manifest["weather_ids"]
    assert isinstance(pins, list)
    assert pins == []
    held_run(GATE_ICON - 5 * DAY, fetched_at=morning.now)

    current = history_refusal(site, (TOMORROW,), HISTORY_THRESHOLDS, as_of=REFERENCE)
    pinned = history_refusal(
        site, (TOMORROW,), HISTORY_THRESHOLDS, as_of=REFERENCE, weather_ids=pins
    )
    assert current is not None
    assert pinned is not None
    assert (1, 11) in current[TOMORROW].member_meter_counts
    assert set(pinned[TOMORROW].member_meter_counts) == {(0, 0)}


@pytest.mark.parametrize("guard", [False, True])
def test_year_of_superseded_arrays_is_never_loaded(morning: Morning, guard: bool) -> None:
    morning.now = REFERENCE - TICK
    morning.meter_day(REFERENCE.date() - 4 * DAY)
    site = _site(morning)
    older = set()
    newer = set()
    for offset in range(365):
        run = GATE_ICON - offset * DAY
        older.add(held_run(run, fetched_at=morning.now).pk)
        newer.add(held_run(run, fetched_at=morning.now, version=2).pk)
    with CaptureQueriesContext(connection) as queries:
        if guard:
            history_refusal(site, (TOMORROW,), ZERO_HISTORY_THRESHOLDS, as_of=REFERENCE)
        else:
            result = prepare(site, REFERENCE, {})
            assert result.manifest["weather_ids"] == sorted(older | newer)
    reads = [q["sql"] for q in queries if '"hosted_weather_hostedrun"' in q["sql"]]
    arrays = [
        sql for sql in reads if re.search(r'"(ghi|dni|dhi|temperature_2m|wind_speed_10m)"', sql)
    ]
    if guard:
        assert arrays == []
        assert len(reads) == 1
    else:
        assert len(arrays) == 1
        selected = re.search(r'"id" IN \(([\d, ]+)\)', arrays[0])
        assert selected is not None
        assert set(map(int, selected[1].split(","))) == newer
        assert len(reads) == 2
