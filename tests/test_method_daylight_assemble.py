from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from pyracast.forecast_method.contract import (
    DatedFacts,
    Member,
    PlantFacts,
    Site,
    WeatherHour,
)
from pyracast.forecast_method.weather_selection import (
    RunSummary,
    daylight_by_day,
    hours_on,
)
from pyracast.forecast_method.weather_selection import (
    daylight_starts as direct_daylight_starts,
)
from pyracast.method_forecasts import assemble, inputs
from pyracast.method_forecasts.assemble import (
    ZERO_HISTORY_THRESHOLDS,
    HistoryCoverageRefusal,
    HistoryThresholds,
    StoredWeather,
    history_refusal,
    select_weather,
)
from pyracast.method_forecasts.gate import (
    DAY,
    HOUR,
    cycle_at,
    gate_run,
    history_candidates,
    horizons,
)
from pyracast.method_forecasts.inputs import SharedWork, WeatherSite
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import CapacityArray, Row
from pyracast.plants.measurements import Measurement
from pyracast.plants.models import (
    ArrayPlacement,
    MeasurementBasis,
    MountKind,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    ThermalClass,
)
from pyracast.regions.models import Region


def _summary(
    pk: int,
    member: Member,
    first_hour: datetime,
    *,
    kind: str = "single_run",
    hour_count: int | None = None,
    usable_mask: int | None = None,
    version: int = 1,
    available_at: datetime,
    elevation_m: float = 34.0,
) -> RunSummary:
    count = (96 if kind == "single_run" else 24) if hour_count is None else hour_count
    mask = ((1 << count) - 1) if usable_mask is None else usable_mask
    return RunSummary(
        id=pk,
        member=member,
        kind=kind,
        first_hour=first_hour,
        hour_count=count,
        version=version,
        fetched_at=available_at,
        available_at=available_at,
        elevation_m=elevation_m,
        sha256=f"{pk:064x}",
        usable_mask=mask,
    )


def _stored_from_summary(row: RunSummary) -> StoredWeather:
    hours = tuple(
        WeatherHour(
            row.first_hour + idx * HOUR,
            420.0 if row.usable_mask & (1 << idx) else None,
            510.0 if row.usable_mask & (1 << idx) else None,
            110.0 if row.usable_mask & (1 << idx) else None,
            16.0 if row.usable_mask & (1 << idx) else None,
            3.5,
        )
        for idx in range(row.hour_count)
    )
    return StoredWeather(
        id=row.id,
        member=row.member,
        kind="single_run" if row.kind == "single_run" else "fixed_24h",
        initialised_at=row.first_hour if row.kind == "single_run" else None,
        hours=hours,
        fetched_at=row.fetched_at,
        available_at=row.available_at,
        sha256=row.sha256,
        elevation_m=row.elevation_m,
        version=row.version,
    )


def _seed_full_history_summaries(
    slot: datetime,
    first: date,
    end: date,
    zone: str,
    *,
    available_at: datetime,
    members: Sequence[Member] = tuple(Member),
) -> tuple[RunSummary, ...]:
    tomorrow = horizons(slot, zone)[0]
    seen: set[tuple[Member, datetime]] = set()
    rows: list[RunSummary] = []
    next_id = 1
    day = first
    while day <= end:
        for member in members:
            run_start = history_candidates(member, slot, day, tomorrow)[0]
            if (member, run_start) not in seen:
                seen.add((member, run_start))
                rows.append(
                    _summary(
                        next_id,
                        member,
                        run_start,
                        available_at=available_at,
                    )
                )
                next_id += 1
        day += DAY
    for member in members:
        target_run = gate_run(member, slot)
        if (member, target_run) not in seen:
            seen.add((member, target_run))
            rows.append(
                _summary(
                    next_id,
                    member,
                    target_run,
                    available_at=available_at,
                )
            )
            next_id += 1
    return tuple(rows)


def _oracle_history_refusal(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[RunSummary],
    meter_starts: Sequence[datetime],
    target_days: tuple[date, ...],
    thresholds: HistoryThresholds,
    *,
    as_of: datetime,
) -> dict[date, HistoryCoverageRefusal] | None:
    if not target_days:
        return None
    admissible = [row for row in rows if row.available_at <= as_of]
    named: dict[tuple[Member, datetime], list[RunSummary]] = {}
    fixed_by_key: dict[tuple[Member, datetime], RunSummary] = {}
    for row in admissible:
        if row.kind == "single_run":
            named.setdefault((row.member, row.first_hour), []).append(row)
        else:
            fixed_by_key[row.member, row.first_hour] = row

    live_tomorrow = horizons(slot, plant.timezone)[0]
    max_cutoff = max(target_days) - timedelta(days=thresholds.meter_lag_days)
    history_end = min(max_cutoff + DAY, live_tomorrow)
    meter_hours = frozenset(start.astimezone(UTC) for start in meter_starts)
    covered_by_member: dict[Member, dict[date, int]] = {member: {} for member in Member}

    if meter_hours and first < history_end:
        index = assemble.CoverageIndex(admissible)
        candidate_days = index.history_days(first, history_end, plant.timezone)
        daylight = daylight_by_day(
            plant.site, candidate_days, plant.timezone, calculate=direct_daylight_starts
        )
        for day in candidate_days:
            day_light = daylight[day]
            measured = day_light & meter_hours
            if not measured:
                continue
            starts = hours_on(day, plant.timezone)
            for member in Member:
                candidates = history_candidates(member, slot, day, live_tomorrow)
                has_single = any(
                    candidate_row.complete(day_light)
                    for run in candidates
                    for candidate_row in named.get((member, run), ())
                )
                if has_single:
                    count = len(measured)
                else:
                    overlapping = [
                        fixed_row
                        for utc_day in dict.fromkeys(start.date() for start in starts)
                        if (fixed_row := fixed_by_key.get((member, cycle_at(utc_day, 0))))
                        is not None
                    ]
                    count = sum(1 for t in measured if any(r.usable(t) for r in overlapping))
                if count:
                    covered_by_member[member][day] = count

    refusals: dict[date, HistoryCoverageRefusal] = {}
    for target in target_days:
        cutoff = target - timedelta(days=thresholds.meter_lag_days)
        counts = tuple(
            (
                len(
                    valid := [
                        c
                        for d, c in covered_by_member[member].items()
                        if d <= cutoff and c >= thresholds.min_day_hours
                    ]
                ),
                sum(valid),
            )
            for member in Member
        )
        ready = sum(
            days_count >= thresholds.min_meter_days and hours_sum >= thresholds.min_meter_hours
            for days_count, hours_sum in counts
        )
        if ready >= thresholds.min_members:
            return None
        refusals[target] = HistoryCoverageRefusal(counts)
    return refusals


def test_per_day_daylight_memoizer_matches_direct_spa_across_dst_and_avoids_recomputation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = "Europe/Berlin"
    site = Site(52.52, 13.405, 34.0)
    first = date(2026, 1, 1)
    slot = datetime(2027, 1, 4, 5, 50, tzinfo=UTC)
    today = date(2027, 1, 4)
    tomorrow, day_after = horizons(slot, zone)
    assert (tomorrow, day_after) == (date(2027, 1, 5), date(2027, 1, 6))

    spring_dst = date(2026, 3, 29)
    autumn_dst = date(2026, 10, 25)
    assert len(hours_on(spring_dst, zone)) == 23
    assert len(hours_on(autumn_dst, zone)) == 25

    plant = PlantFacts(site, zone, (DatedFacts(first, 50.0, 40.0),), ())
    rows = _seed_full_history_summaries(slot, first, day_after, zone, available_at=slot)
    meter_starts = tuple(
        start
        for offset in range((today - first).days)
        for start in hours_on(first + offset * DAY, zone)
    )
    thresholds = HistoryThresholds(
        meter_lag_days=2,
        min_day_hours=3,
        min_meter_days=30,
        min_meter_hours=180,
        min_members=2,
    )

    # Reference outputs computed before isolating the per-day daylight cache.
    from collections import OrderedDict

    from pyracast.forecast_method import weather_selection
    from pyracast.forecast_method.sun import daylight_hours as real_daylight_hours
    from pyracast.method_forecasts.assemble import cached_daylight_by_day

    expected_all_days = tuple(
        first + offset * DAY for offset in range((day_after - first).days + 1)
    )
    direct_daylight = daylight_by_day(
        site, expected_all_days, zone, calculate=direct_daylight_starts
    )
    assert direct_daylight[spring_dst]
    assert direct_daylight[autumn_dst]

    evaluated_hours = 0

    def spy_daylight_hours(target_site: Site, epochs: Any) -> Any:
        nonlocal evaluated_hours
        evaluated_hours += len(epochs)
        return real_daylight_hours(target_site, epochs)

    isolated_cache: OrderedDict[Any, frozenset[datetime]] = OrderedDict()
    monkeypatch.setattr(assemble, "_daylight_cache", isolated_cache)
    direct_daylight_starts.cache_clear()
    monkeypatch.setattr(weather_selection, "daylight_hours", spy_daylight_hours)

    # Cold cache direct equality on 23h and 25h DST days.
    cold_dst = cached_daylight_by_day(site, (spring_dst, autumn_dst), zone)
    assert cold_dst == {
        spring_dst: direct_daylight[spring_dst],
        autumn_dst: direct_daylight[autumn_dst],
    }

    refusal = history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_starts,
        (today, tomorrow, day_after),
        thresholds,
        as_of=slot,
    )
    # Partial cache direct equality (DST days + newest history_refusal days cached, older missing).
    partial_all = cached_daylight_by_day(site, expected_all_days, zone)
    assert partial_all == direct_daylight

    ahead_selection = select_weather(
        plant, slot, first, rows, as_of=slot, target_days=(tomorrow, day_after)
    )
    today_selection = select_weather(plant, slot, first, rows, as_of=slot, target_days=(today,))

    assert refusal is None
    total_unique_hours = sum(len(hours_on(day, zone)) for day in expected_all_days)
    # Across cold DST + history_refusal + partial + ahead + today, no day's SPA hours run twice.
    assert evaluated_hours == total_unique_hours

    # Warm cache direct equality and repeat selections run zero new SPA hours.
    hours_after_first_round = evaluated_hours
    assert cached_daylight_by_day(site, expected_all_days, zone) == direct_daylight
    repeat_ahead = select_weather(
        plant, slot, first, rows, as_of=slot, target_days=(tomorrow, day_after)
    )
    repeat_today = select_weather(plant, slot, first, rows, as_of=slot, target_days=(today,))
    assert evaluated_hours == hours_after_first_round
    assert repeat_ahead == ahead_selection
    assert repeat_today == today_selection

    assert all(entry.run.complete(direct_daylight[entry.day]) for entry in ahead_selection.targets)
    assert len(ahead_selection.targets) == 2 * len(Member)
    assert today_selection.days == (today,)
    assert all(entry.day < today for entry in today_selection.history)
    assert any(entry.day == spring_dst for entry in today_selection.history)
    assert any(entry.day == autumn_dst for entry in today_selection.history)

    # Distinct timezone (24h vs 23h/25h DST) and distinct altitude on the exact same DST dates
    # must never collide in the per-day daylight cache.
    high_site = Site(52.52, 13.405, 2200.0)
    istanbul = "Europe/Istanbul"
    assert len(hours_on(spring_dst, istanbul)) == 24
    assert len(hours_on(autumn_dst, istanbul)) == 24

    for check_site, check_zone in (
        (site, zone),
        (high_site, zone),
        (site, istanbul),
        (high_site, istanbul),
    ):
        direct_probe = daylight_by_day(
            check_site,
            (spring_dst, autumn_dst),
            check_zone,
            calculate=direct_daylight_starts,
        )
        assert cached_daylight_by_day(check_site, (spring_dst, autumn_dst), check_zone) == (
            direct_probe
        )
        probe_plant = PlantFacts(check_site, check_zone, (), ())
        probe_slot = datetime(2026, 10, 26, 5, 50, tzinfo=UTC)
        probe_rows = _seed_full_history_summaries(
            probe_slot,
            spring_dst - DAY,
            autumn_dst + 2 * DAY,
            check_zone,
            available_at=probe_slot,
        )
        got = select_weather(
            probe_plant,
            probe_slot,
            spring_dst,
            probe_rows,
            as_of=probe_slot,
            target_days=(autumn_dst,),
        )
        assert len(got.targets) == len(Member)
        for target_entry in got.targets:
            assert target_entry.run.complete(direct_probe[target_entry.day])


def test_history_refusal_early_exit_is_bit_equal_across_normal_refusal_borderline_and_dst_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = "Europe/Berlin"
    site = Site(52.52, 13.405, 34.0)
    first = date(2026, 7, 1)
    slot = datetime(2026, 11, 10, 5, 50, tzinfo=UTC)
    today = date(2026, 11, 10)
    tomorrow, day_after = horizons(slot, zone)
    plant = PlantFacts(site, zone, (DatedFacts(first, 50.0, 40.0),), ())
    rows = _seed_full_history_summaries(slot, first, day_after, zone, available_at=slot)
    thresholds_30 = HistoryThresholds(
        meter_lag_days=2,
        min_day_hours=3,
        min_meter_days=30,
        min_meter_hours=180,
        min_members=2,
    )
    thresholds_7 = HistoryThresholds(
        meter_lag_days=2,
        min_day_hours=3,
        min_meter_days=7,
        min_meter_hours=40,
        min_members=2,
    )

    all_history_days = tuple(first + offset * DAY for offset in range((today - first).days))
    assert len(all_history_days) == 132
    assert date(2026, 10, 25) in all_history_days  # 25-hour DST fall-back day included

    full_meter = tuple(start for day in all_history_days for start in hours_on(day, zone))

    # 1. Mature plant early-exits without evaluating SPA across all 132 history days.
    for thresholds, max_expected_spa_hours in ((thresholds_7, 25 * 25), (thresholds_30, 45 * 25)):
        spa_hours = 0

        def count_spa(target_site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
            nonlocal spa_hours
            spa_hours += len(starts)
            return direct_daylight_starts(target_site, starts)

        monkeypatch.setattr(assemble, "daylight_starts", count_spa)
        outcome = history_refusal(
            plant,
            slot,
            first,
            rows,
            full_meter,
            (today, tomorrow, day_after),
            thresholds,
            as_of=slot,
        )
        expected = _oracle_history_refusal(
            plant,
            slot,
            first,
            rows,
            full_meter,
            (today, tomorrow, day_after),
            thresholds,
            as_of=slot,
        )
        assert outcome is None
        assert outcome == expected
        assert 0 < spa_hours <= max_expected_spa_hours

    # 2. Short meter history (5 days of meter out of 132 days of weather) evaluates SPA only on
    # the 5 measured days and returns bit-identical refusal counts.
    short_spa_hours = 0

    def count_short_spa(target_site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
        nonlocal short_spa_hours
        short_spa_hours += len(starts)
        return direct_daylight_starts(target_site, starts)

    monkeypatch.setattr(assemble, "daylight_starts", count_short_spa)
    five_day_meter = tuple(start for day in all_history_days[-5:] for start in hours_on(day, zone))
    short_outcome = history_refusal(
        plant,
        slot,
        first,
        rows,
        five_day_meter,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )
    assert short_outcome is not None
    assert short_outcome == _oracle_history_refusal(
        plant,
        slot,
        first,
        rows,
        five_day_meter,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )
    assert short_spa_hours <= 5 * 25

    monkeypatch.setattr(assemble, "daylight_starts", direct_daylight_starts)

    # 3. Borderline 29 vs 30 days & horizon-straddling day (today-1 helps tomorrow/day_after only).
    days_up_to_today_cutoff = [day for day in all_history_days if day <= today - 2 * DAY]
    meter_29_days = tuple(
        start for day in days_up_to_today_cutoff[-29:] for start in hours_on(day, zone)
    )
    refusal_29 = history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_29_days,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )
    assert refusal_29 is not None
    assert refusal_29 == _oracle_history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_29_days,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )
    assert all(pair[0] == 29 for pair in refusal_29[day_after].member_meter_counts)

    # Adding readings on (today - 1 day) gives 29 days for (today,) cutoff, 30 days for tomorrow!
    meter_horizon_edge = meter_29_days + hours_on(today - DAY, zone)
    only_today_refusal = history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_horizon_edge,
        (today,),
        thresholds_30,
        as_of=slot,
    )
    assert only_today_refusal is not None
    assert only_today_refusal == _oracle_history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_horizon_edge,
        (today,),
        thresholds_30,
        as_of=slot,
    )
    all_targets_outcome = history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_horizon_edge,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )
    assert all_targets_outcome is None
    assert all_targets_outcome == _oracle_history_refusal(
        plant,
        slot,
        first,
        rows,
        meter_horizon_edge,
        (today, tomorrow, day_after),
        thresholds_30,
        as_of=slot,
    )

    # 4. Borderline 179 vs 180 hours across exactly 30 counted days, plus 2-hour (< min_day_hours)
    # uncounted days, 1-member vs 2-member tie/missingness, fixed_24h partial masks, and as_of.
    daylight_map = daylight_by_day(site, all_history_days, zone, calculate=direct_daylight_starts)
    thirty_days = days_up_to_today_cutoff[-30:]
    extra_two_hour_day = days_up_to_today_cutoff[-31]
    assert all(len(daylight_map[day]) >= 6 for day in thirty_days)

    hours_179: list[datetime] = list(sorted(daylight_map[extra_two_hour_day])[:2])
    for idx, day in enumerate(thirty_days):
        take = 5 if idx == 0 else 6  # 5 + 29 * 6 = 179 measured daylight hours across 30 days
        hours_179.extend(sorted(daylight_map[day])[:take])

    two_member_rows = list(
        _seed_full_history_summaries(
            slot,
            first,
            day_after,
            zone,
            available_at=slot,
            members=(Member.ICON_GLOBAL,),
        )
    )
    # Second member (GFS) covered via fixed_24h runs; future-fetched AIFS excluded by as_of;
    # zero-hour fixed_24h IFS ignored.
    next_pk = 10_000
    seen_utc_days: set[date] = set()
    for day in (*thirty_days, extra_two_hour_day):
        for start in hours_on(day, zone):
            seen_utc_days.add(start.date())
    for utc_day in sorted(seen_utc_days):
        utc_start = cycle_at(utc_day, 0)
        two_member_rows.append(
            _summary(next_pk, Member.GFS, utc_start, kind="fixed_24h", available_at=slot)
        )
        two_member_rows.append(
            _summary(
                next_pk + 1,
                Member.IFS025,
                utc_start,
                kind="fixed_24h",
                hour_count=0,
                usable_mask=0,
                available_at=slot,
            )
        )
        two_member_rows.append(
            _summary(
                next_pk + 2,
                Member.AIFS025,
                utc_start,
                kind="fixed_24h",
                available_at=slot + timedelta(minutes=1),
            )
        )
        next_pk += 3

    refusal_179 = history_refusal(
        plant,
        slot,
        first,
        two_member_rows,
        hours_179,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )
    assert refusal_179 is not None
    assert refusal_179 == _oracle_history_refusal(
        plant,
        slot,
        first,
        two_member_rows,
        hours_179,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )
    assert refusal_179[tomorrow].member_meter_counts == ((30, 179), (0, 0), (0, 0), (30, 179))

    # Add 1 more daylight hour on thirty_days[0] -> 180 hours on ICON and GFS -> passes (None)!
    hours_180 = [*hours_179, sorted(daylight_map[thirty_days[0]])[5]]
    passed_180 = history_refusal(
        plant,
        slot,
        first,
        two_member_rows,
        hours_180,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )
    assert passed_180 is None
    assert passed_180 == _oracle_history_refusal(
        plant,
        slot,
        first,
        two_member_rows,
        hours_180,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )

    # Drop 1 GFS usable hour so only 1 member (ICON) reaches (30, 180) and GFS has (30, 179):
    one_hour_missing = sorted(daylight_map[thirty_days[-1]])[0]
    target_utc_start = cycle_at(one_hour_missing.date(), 0)
    hour_offset = (one_hour_missing - target_utc_start) // HOUR
    gfs_with_gap = [
        _summary(
            row.id,
            row.member,
            row.first_hour,
            kind=row.kind,
            usable_mask=row.usable_mask & ~(1 << hour_offset),
            available_at=row.available_at,
        )
        if row.member == Member.GFS and row.first_hour == target_utc_start
        else row
        for row in two_member_rows
    ]
    refusal_one_member = history_refusal(
        plant,
        slot,
        first,
        gfs_with_gap,
        hours_180,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )
    assert refusal_one_member is not None
    assert refusal_one_member == _oracle_history_refusal(
        plant,
        slot,
        first,
        gfs_with_gap,
        hours_180,
        (today, tomorrow),
        thresholds_30,
        as_of=slot,
    )
    assert refusal_one_member[tomorrow].member_meter_counts == (
        (30, 180),
        (0, 0),
        (0, 0),
        (30, 179),
    )

    # Spring-forward 23h DST day (2026-03-29) and ZERO_HISTORY_THRESHOLDS parity.
    spring_slot = datetime(2026, 4, 5, 5, 50, tzinfo=UTC)
    spring_first = date(2026, 3, 25)
    spring_rows = _seed_full_history_summaries(
        spring_slot, spring_first, date(2026, 4, 7), zone, available_at=spring_slot
    )
    spring_meter = tuple(
        start for offset in range(10) for start in hours_on(spring_first + offset * DAY, zone)
    )
    for thresh in (ZERO_HISTORY_THRESHOLDS, thresholds_7, thresholds_30):
        assert history_refusal(
            plant,
            spring_slot,
            spring_first,
            spring_rows,
            spring_meter,
            (date(2026, 4, 5), date(2026, 4, 6)),
            thresh,
            as_of=spring_slot,
        ) == _oracle_history_refusal(
            plant,
            spring_slot,
            spring_first,
            spring_rows,
            spring_meter,
            (date(2026, 4, 5), date(2026, 4, 6)),
            thresh,
            as_of=spring_slot,
        )


def test_shared_work_reuses_coverage_index_and_history_selection_without_cross_group_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone = "Europe/Istanbul"
    location = Site(39.0, 35.0, 1000.0)
    first = date(2025, 12, 8)
    slot = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
    as_of = slot + timedelta(seconds=5)
    today = date(2026, 12, 10)
    tomorrow, day_after = horizons(slot, zone)
    assert (tomorrow, day_after) == (date(2026, 12, 11), date(2026, 12, 12))

    region = Region(pk=1, tenant_id=1, latitude=39.0, longitude=35.0, timezone=zone, revision=1)
    plant_model = Plant(pk=10, region=region)
    facts = PlantMethodFacts(
        pk=20,
        plant=plant_model,
        revision=1,
        latitude=39.0,
        longitude=35.0,
        altitude_m=1000.0,
        history_from=first,
    )
    capacity = PlantCapacity(pk=30, plant=plant_model, revision=1)
    config = PlantConfiguration(
        pk=40,
        plant=plant_model,
        region=region,
        revision=1,
        region_revision=1,
        latitude=39.0,
        longitude=35.0,
        timezone=zone,
        production_start=first,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        code_run=1,
    )
    array = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.GROUND,
        mount=MountKind.SINGLE_AXIS,
        axis_azimuth=180.0,
        gcr=0.35,
        max_angle=55.0,
        backtrack=True,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.FREESTANDING,
    )
    cap_rows = (Row(1, first, 40.0, 50.0, inverter_capacity_mw=40.0, arrays=(array,)),)
    plant_facts = PlantFacts(location, zone, (), ())
    site = WeatherSite(
        plant=plant_facts,
        facts=facts,
        capacity=capacity,
        slot=slot,
        mode=Mode.PAID,
        measurement_basis=MeasurementBasis.AC_GENERATION,
    )

    base_summaries = _seed_full_history_summaries(slot, first, day_after, zone, available_at=as_of)
    later_as_of = as_of + timedelta(minutes=1)
    newer_target_run = _summary(
        99_999,
        Member.ICON_GLOBAL,
        gate_run(Member.ICON_GLOBAL, slot),
        version=2,
        available_at=later_as_of,
    )
    all_summaries = (*base_summaries, newer_target_run)
    stored_by_id = {row.id: _stored_from_summary(row) for row in all_summaries}

    measurements = tuple(
        Measurement(
            starts_at=start,
            ends_at=start + HOUR,
            energy_mwh=12.5,
            quality="measured",
            source="epias_realtime",
            pk=None,
            recorded_at=slot - HOUR,
            snapshot=None,
        )
        for offset in range((today - first).days)
        for start in hours_on(first + offset * DAY, zone)[6:16]
    )

    import pyracast.plants.capacity as plant_capacity

    monkeypatch.setattr(plant_capacity, "capacity_rows", lambda _cap: cap_rows)
    monkeypatch.setattr(inputs, "capacity_rows", lambda _cap: cap_rows)
    monkeypatch.setattr(inputs, "select_incidents", lambda *_a, **_kw: ())
    monkeypatch.setattr(inputs, "meter_configuration_snapshot", lambda *_a, **_kw: ([config], 1))
    monkeypatch.setattr(inputs, "meter_configurations_at", lambda *_a, **_kw: [config])
    monkeypatch.setattr(inputs, "stood_hours", lambda *_a, **_kw: ())
    monkeypatch.setattr(inputs, "false_zeros", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        inputs,
        "select_configuration_meter",
        lambda *_a, **_kw: (list(measurements), 0),
    )

    def fake_visible_snapshot(
        _site: WeatherSite,
        *,
        as_of: datetime,
        weather_ids: list[int] | None = None,
        withdrawal_as_of: datetime | None = None,
    ) -> tuple[RunSummary, ...]:
        del withdrawal_as_of
        allowed = None if weather_ids is None else set(weather_ids)
        return tuple(
            row
            for row in all_summaries
            if row.available_at <= as_of and (allowed is None or row.id in allowed)
        )

    monkeypatch.setattr(inputs, "visible_weather_snapshot", fake_visible_snapshot)
    monkeypatch.setattr(
        SharedWork,
        "read_weather_rows",
        lambda _self, chosen_ids: [stored_by_id[pk] for pk in sorted(chosen_ids)],
    )

    thresholds = HistoryThresholds(2, 3, 30, 180, 2)
    pinned_ids = [row.id for row in base_summaries]

    # Reference outputs without SharedWork.
    unshared_refusal = inputs.history_refusal(
        site, (today, tomorrow, day_after), thresholds, as_of=as_of, weather_ids=pinned_ids
    )
    unshared_ahead = inputs.prepare_evidence(
        site, as_of, {}, weather_ids=pinned_ids, target_days=(tomorrow, day_after)
    )
    unshared_today = inputs.prepare_evidence(
        site, as_of, {}, weather_ids=pinned_ids, target_days=(today,)
    )

    # Spy on CoverageIndex construction and _select_history_day calls under SharedWork.
    counts: Counter[str] = Counter()
    real_coverage_index = assemble.CoverageIndex
    real_select_history_day = assemble._select_history_day

    class CountingCoverageIndex(real_coverage_index):  # type: ignore[valid-type, misc]
        def __init__(self, rows: Iterable[RunSummary]) -> None:
            counts["CoverageIndex"] += 1
            super().__init__(rows)

    def counting_select_history_day(*args: Any, **kwargs: Any) -> Any:
        counts["_select_history_day"] += 1
        return real_select_history_day(*args, **kwargs)

    monkeypatch.setattr(assemble, "CoverageIndex", CountingCoverageIndex)
    monkeypatch.setattr(assemble, "_select_history_day", counting_select_history_day)

    shared = SharedWork()
    shared_refusal = inputs.history_refusal(
        site,
        (today, tomorrow, day_after),
        thresholds,
        as_of=as_of,
        weather_ids=pinned_ids,
        shared=shared,
    )
    shared_ahead = inputs.prepare_evidence(
        site,
        as_of,
        {},
        weather_ids=pinned_ids,
        target_days=(tomorrow, day_after),
        shared=shared,
    )
    select_calls_before_today = counts["_select_history_day"]
    shared_today = inputs.prepare_evidence(
        site,
        as_of,
        {},
        weather_ids=pinned_ids,
        target_days=(today,),
        shared=shared,
    )

    assert shared_refusal is None
    assert shared_refusal == unshared_refusal
    assert shared_ahead.weather_selection == unshared_ahead.weather_selection
    assert shared_ahead.target_runs == unshared_ahead.target_runs
    assert shared_ahead.weather_selection.digest(zone) == unshared_ahead.weather_selection.digest(
        zone
    )
    assert shared_today.weather_selection == unshared_today.weather_selection
    assert shared_today.target_runs == unshared_today.target_runs
    assert shared_today.weather_selection.digest(zone) == unshared_today.weather_selection.digest(
        zone
    )

    # CoverageIndex is built once across all 3 calls, and Group 2 (`today`) runs 0 history-day
    # selections because its 367 history days (< today) are already cached from ahead.
    assert counts["CoverageIndex"] == 1
    assert counts["_select_history_day"] == len(
        {e.day for e in shared_ahead.weather_selection.history}
    )
    assert counts["_select_history_day"] == select_calls_before_today

    # Re-running history_refusal on the warmed SharedWork reuses cached per-day selections with
    # zero extra CoverageIndex or _select_history_day calls.
    repeat_refusal = inputs.history_refusal(
        site,
        (today, tomorrow, day_after),
        thresholds,
        as_of=as_of,
        weather_ids=pinned_ids,
        shared=shared,
    )
    assert repeat_refusal is None
    assert counts["CoverageIndex"] == 1
    assert counts["_select_history_day"] == select_calls_before_today

    # Strict cross-group target/history boundary checks:
    assert shared_ahead.weather_selection.days == (tomorrow, day_after)
    assert {entry.day for entry in shared_ahead.weather_selection.targets} == {tomorrow, day_after}
    assert any(entry.day == today for entry in shared_ahead.weather_selection.history)

    assert shared_today.weather_selection.days == (today,)
    assert {entry.day for entry in shared_today.weather_selection.targets} == {today}
    assert all(entry.day < today for entry in shared_today.weather_selection.history)

    # Changing as_of or weather_ids on the same SharedWork must NEVER leak cached runs.
    later_ahead = inputs.prepare_evidence(
        site,
        later_as_of,
        {},
        target_days=(tomorrow, day_after),
        shared=shared,
    )
    assert (
        later_ahead.target_runs[tomorrow.isoformat()][Member.ICON_GLOBAL.value]["id"]
        == newer_target_run.id
    )
    assert (
        shared_ahead.target_runs[tomorrow.isoformat()][Member.ICON_GLOBAL.value]["id"]
        != newer_target_run.id
    )

    without_icon_targets = [
        row.id
        for row in base_summaries
        if not (
            row.member == Member.ICON_GLOBAL
            and row.first_hour == gate_run(Member.ICON_GLOBAL, slot)
        )
    ]
    restricted = inputs.prepare_evidence(
        site,
        as_of,
        {},
        weather_ids=without_icon_targets,
        target_days=(day_after,),
        shared=shared,
    )
    assert Member.ICON_GLOBAL.value not in restricted.target_runs[day_after.isoformat()]

    # Empty meter readings in history_refusal must not poison SharedWork with an empty snapshot.
    monkeypatch.setattr(inputs, "select_configuration_meter", lambda *_a, **_kw: ([], 0))
    empty_meter_shared = SharedWork()
    empty_refusal = inputs.history_refusal(
        site,
        (today, tomorrow, day_after),
        thresholds,
        as_of=as_of,
        weather_ids=pinned_ids,
        shared=empty_meter_shared,
    )
    assert empty_refusal is not None
    after_empty = inputs.prepare_evidence(
        site,
        as_of,
        {},
        weather_ids=pinned_ids,
        target_days=(tomorrow, day_after),
        shared=empty_meter_shared,
    )
    assert after_empty.weather_selection == unshared_ahead.weather_selection

    full_shared = inputs.prepare(
        site,
        as_of,
        {},
        weather_ids=pinned_ids,
        target_days=(today,),
        shared=empty_meter_shared,
    )
    full_unshared = inputs.prepare(
        site,
        as_of,
        {},
        weather_ids=pinned_ids,
        target_days=(today,),
    )
    assert full_shared == full_unshared


def test_daylight_cache_eviction_validation_and_night_gap_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections import OrderedDict

    from pyracast.method_forecasts.assemble import (
        CoverageIndex,
        SharedWeather,
        cached_daylight_by_day,
    )

    site = Site(39.0, 35.0, 1000.0)
    zone = "Europe/Istanbul"

    # Empty day list returns empty dict without touching SPA in both direct and cached helpers.
    assert daylight_by_day(site, (), zone, calculate=direct_daylight_starts) == {}
    assert cached_daylight_by_day(site, (), zone) == {}

    # Non-finite coordinates/altitude bypass cache and raise the standard sun_path ValueError.
    with pytest.raises(ValueError, match="Invalid site coordinates or altitude"):
        cached_daylight_by_day(Site(39.0, 35.0, float("nan")), (date(2026, 6, 1),), zone)

    # Bounded LRU eviction order: capacity 2 with A, B, A, C keeps A and evicts B.
    from pyracast.forecast_method import weather_selection
    from pyracast.forecast_method.sun import daylight_hours as real_dh

    with monkeypatch.context() as patch:
        isolated_cache: OrderedDict[Any, frozenset[datetime]] = OrderedDict()
        patch.setattr(assemble, "_daylight_cache", isolated_cache)
        patch.setattr(assemble, "_DAYLIGHT_CACHE_LIMIT", 2)
        direct_daylight_starts.cache_clear()
        lru_spa_calls = 0

        def count_dh(target_site: Site, epochs: Any) -> Any:
            nonlocal lru_spa_calls
            lru_spa_calls += 1
            return real_dh(target_site, epochs)

        patch.setattr(weather_selection, "daylight_hours", count_dh)
        day_1, day_2, day_3 = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)
        assert cached_daylight_by_day(site, (day_1,), zone)
        assert lru_spa_calls == 1
        assert cached_daylight_by_day(site, (day_2,), zone)
        assert lru_spa_calls == 2
        # Touching A promotes A to MRU without recomputing.
        assert cached_daylight_by_day(site, (day_1,), zone)
        assert lru_spa_calls == 2
        # Inserting C evicts LRU entry B while keeping A.
        assert cached_daylight_by_day(site, (day_3,), zone)
        assert lru_spa_calls == 3
        assert len(isolated_cache) == 2
        # A is still cached in _daylight_cache (0 new SPA calls even after clearing
        # daylight_starts's inner @lru_cache); B was evicted and must be recomputed (+1 SPA call).
        direct_daylight_starts.cache_clear()
        assert cached_daylight_by_day(site, (day_1,), zone)
        assert lru_spa_calls == 3
        assert cached_daylight_by_day(site, (day_2,), zone)
        assert lru_spa_calls == 4

    # CoverageIndex.history_days handles empty index and first >= end cleanly.
    empty_index = CoverageIndex(())
    assert empty_index.history_days(date(2026, 1, 1), date(2026, 1, 5), zone) == ()
    slot = datetime(2026, 6, 10, 5, 40, tzinfo=UTC)
    sample_rows = _seed_full_history_summaries(
        slot, date(2026, 6, 1), date(2026, 6, 12), zone, available_at=slot
    )
    non_empty_index = CoverageIndex(sample_rows)
    assert non_empty_index.history_days(date(2026, 6, 5), date(2026, 6, 5), zone) == ()
    assert non_empty_index.history_days(date(2026, 6, 6), date(2026, 6, 5), zone) == ()

    # Mismatched SharedWeather (different rows or as_of) is never reused by select_weather or
    # history_refusal.
    plant = PlantFacts(site, zone, (), ())
    stale = SharedWeather(site, zone, slot, sample_rows[:2], as_of=slot)
    assert select_weather(
        plant, slot, date(2026, 6, 1), sample_rows, as_of=slot, shared_weather=stale
    ) == select_weather(plant, slot, date(2026, 6, 1), sample_rows, as_of=slot)

    # Night-only meter hours on one day (`measured` empty) and fixed_24h row missing all measured
    # daylight hours (`covered_count == 0`) match oracle refusal counts.
    day_a = date(2026, 6, 4)
    day_b = date(2026, 6, 5)
    daylight_ab = daylight_by_day(site, (day_a, day_b), zone, calculate=direct_daylight_starts)
    night_on_a = [t for t in hours_on(day_a, zone) if t not in daylight_ab[day_a]]
    assert night_on_a
    lit_on_b = sorted(daylight_ab[day_b])[:4]
    # Fixed_24h row on day_b has usable_mask=1 (only 00:00 UTC night hour usable, 0 daylight).
    fixed_night_only = (
        _summary(
            1, Member.GFS, cycle_at(day_b, 0), kind="fixed_24h", usable_mask=1, available_at=slot
        ),
        _summary(
            2,
            Member.GFS,
            cycle_at(day_b - DAY, 0),
            kind="fixed_24h",
            usable_mask=1,
            available_at=slot,
        ),
    )
    thresh = HistoryThresholds(2, 3, 2, 6, 1)
    meter_ab = (*night_on_a[:2], *lit_on_b)
    got_refusal = history_refusal(
        plant,
        slot,
        date(2026, 6, 1),
        fixed_night_only,
        meter_ab,
        (date(2026, 6, 10),),
        thresh,
        as_of=slot,
        shared_weather=stale,
    )
    assert got_refusal == _oracle_history_refusal(
        plant,
        slot,
        date(2026, 6, 1),
        fixed_night_only,
        meter_ab,
        (date(2026, 6, 10),),
        thresh,
        as_of=slot,
    )
    assert got_refusal is not None
    assert got_refusal[date(2026, 6, 10)].member_meter_counts == ((0, 0), (0, 0), (0, 0), (0, 0))

    # Multi-batch exact-multiple refusal (`32 == 2 * 16` measured days with only 1 member < 2)
    # exercises batch rollover and exact-multiple completion identically to the oracle.
    multi_slot = datetime(2026, 7, 15, 5, 40, tzinfo=UTC)
    multi_first = date(2026, 6, 1)
    one_member_32 = _seed_full_history_summaries(
        multi_slot,
        multi_first,
        date(2026, 7, 17),
        zone,
        available_at=multi_slot,
        members=(Member.ICON_GLOBAL,),
    )
    meter_32 = tuple(
        start for offset in range(32) for start in hours_on(multi_first + offset * DAY, zone)
    )
    thresh_12 = HistoryThresholds(2, 3, 12, 60, 2)  # batch_size = min(max(12 + 4, 16), 64) = 16
    multi_refusal = history_refusal(
        plant,
        multi_slot,
        multi_first,
        one_member_32,
        meter_32,
        (date(2026, 7, 15),),
        thresh_12,
        as_of=multi_slot,
    )
    assert multi_refusal is not None
    assert multi_refusal == _oracle_history_refusal(
        plant,
        multi_slot,
        multi_first,
        one_member_32,
        meter_32,
        (date(2026, 7, 15),),
        thresh_12,
        as_of=multi_slot,
    )


def test_dst_fallback_fold_as_of_and_slot_never_collide_or_leak_future_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    import pyracast.plants.capacity as plant_capacity
    from pyracast.method_forecasts.assemble import SharedWeather

    ny = ZoneInfo("America/New_York")
    zone = "America/New_York"
    location = Site(40.7128, -74.0060, 10.0)
    first = date(2026, 10, 20)
    fold_0 = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)  # 05:30 UTC
    fold_1 = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1)  # 06:30 UTC
    assert fold_0 == fold_1  # PEP 495 same-zone fold equality hazard
    assert fold_0.astimezone(UTC) < fold_1.astimezone(UTC)

    slot = datetime(2026, 11, 1, 10, 50, tzinfo=UTC)
    tomorrow, day_after = horizons(slot, zone)

    region = Region(
        pk=1, tenant_id=1, latitude=40.7128, longitude=-74.0060, timezone=zone, revision=1
    )
    plant_model = Plant(pk=11, region=region)
    facts = PlantMethodFacts(
        pk=21,
        plant=plant_model,
        revision=1,
        latitude=40.7128,
        longitude=-74.0060,
        altitude_m=10.0,
        history_from=first,
    )
    capacity = PlantCapacity(pk=31, plant=plant_model, revision=1)
    config = PlantConfiguration(
        pk=41,
        plant=plant_model,
        region=region,
        revision=1,
        region_revision=1,
        latitude=40.7128,
        longitude=-74.0060,
        timezone=zone,
        production_start=first,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        code_run=1,
    )
    array = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.GROUND,
        mount=MountKind.SINGLE_AXIS,
        axis_azimuth=180.0,
        gcr=0.35,
        max_angle=55.0,
        backtrack=True,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.FREESTANDING,
    )
    cap_rows = (Row(1, first, 40.0, 50.0, inverter_capacity_mw=40.0, arrays=(array,)),)
    site = WeatherSite(
        plant=PlantFacts(location, zone, (), ()),
        facts=facts,
        capacity=capacity,
        slot=slot,
        mode=Mode.PAID,
        measurement_basis=MeasurementBasis.AC_GENERATION,
    )

    run_start = gate_run(Member.ICON_GLOBAL, slot)
    v1 = _summary(
        101,
        Member.ICON_GLOBAL,
        run_start,
        version=1,
        available_at=datetime(2026, 11, 1, 5, 0, tzinfo=UTC),
    )
    v2 = _summary(
        102,
        Member.ICON_GLOBAL,
        run_start,
        version=2,
        available_at=datetime(2026, 11, 1, 6, 0, tzinfo=UTC),
    )
    v_fold1 = _summary(103, Member.GFS, gate_run(Member.GFS, slot), version=2, available_at=fold_1)
    all_rows = (v1, v2, v_fold1)
    stored_by_id = {row.id: _stored_from_summary(row) for row in all_rows}

    monkeypatch.setattr(plant_capacity, "capacity_rows", lambda _cap: cap_rows)
    monkeypatch.setattr(inputs, "capacity_rows", lambda _cap: cap_rows)
    monkeypatch.setattr(inputs, "select_incidents", lambda *_a, **_kw: ())
    monkeypatch.setattr(inputs, "meter_configuration_snapshot", lambda *_a, **_kw: ([config], 1))
    monkeypatch.setattr(inputs, "meter_configurations_at", lambda *_a, **_kw: [config])
    monkeypatch.setattr(inputs, "stood_hours", lambda *_a, **_kw: ())
    monkeypatch.setattr(inputs, "false_zeros", lambda *_a, **_kw: ())
    monkeypatch.setattr(inputs, "select_configuration_meter", lambda *_a, **_kw: ([], 0))
    monkeypatch.setattr(
        inputs,
        "visible_weather_snapshot",
        lambda _s, *, as_of, weather_ids=None, withdrawal_as_of=None: tuple(
            r for r in all_rows if r.available_at.astimezone(UTC) <= as_of.astimezone(UTC)
        ),
    )
    monkeypatch.setattr(
        SharedWork,
        "read_weather_rows",
        lambda _self, chosen_ids: [stored_by_id[pk] for pk in sorted(chosen_ids)],
    )

    # Test both (fold_1 -> fold_0) and (fold_0 -> fold_1) orders on the same SharedWork.
    for first_as_of, second_as_of, first_expected, second_expected in (
        (fold_1, fold_0, v2.id, v1.id),
        (fold_0, fold_1, v1.id, v2.id),
    ):
        shared = SharedWork()
        res_first = inputs.prepare(
            site, first_as_of, {}, target_days=(tomorrow, day_after), shared=shared
        )
        res_second = inputs.prepare(
            site, second_as_of, {}, target_days=(tomorrow, day_after), shared=shared
        )
        assert res_first.target_runs[tomorrow.isoformat()][Member.ICON_GLOBAL.value]["id"] == (
            first_expected
        )
        assert res_second.target_runs[tomorrow.isoformat()][Member.ICON_GLOBAL.value]["id"] == (
            second_expected
        )

    # Direct SharedWeather fold isolation on both `as_of` and `slot`, including same-zone fold_1
    # available_at rows.
    sw_fold1 = SharedWeather(location, zone, fold_1, all_rows, as_of=fold_1)
    assert not sw_fold1.matches(location, zone, fold_1, all_rows, fold_0, assemble.daylight_starts)
    assert not sw_fold1.matches(location, zone, fold_0, all_rows, fold_1, assemble.daylight_starts)
    sel_fold0 = select_weather(
        PlantFacts(location, zone, (), ()),
        slot,
        first,
        all_rows,
        as_of=fold_0,
        target_days=(tomorrow,),
    )
    assert [t.run.id for t in sel_fold0.targets] == [v1.id]

    site_slot_0 = replace(site, slot=fold_0)
    site_slot_1 = replace(site, slot=fold_1)
    slot_shared = SharedWork()
    _, sw0 = slot_shared.shared_weather(site_slot_0, as_of=fold_1)
    _, sw1 = slot_shared.shared_weather(site_slot_1, as_of=fold_1)
    assert sw0 is not sw1


def test_custom_unhashable_and_closure_calculators_bypass_global_cache_without_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import weakref
    from dataclasses import dataclass

    from pyracast.forecast_method import weather_selection
    from pyracast.method_forecasts.assemble import cached_daylight_by_day

    site = Site(52.52, 13.405, 34.0)
    zone = "Europe/Berlin"
    autumn_dst = date(2026, 10, 25)
    assert len(hours_on(autumn_dst, zone)) == 25

    # 1. Equal-but-distinct callable instances must never collide.
    class EqualCalc:
        def __init__(self, all_lit: bool) -> None:
            self.all_lit = all_lit

        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualCalc)

        def __hash__(self) -> int:
            return 7

        def __call__(self, _site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
            return frozenset(starts) if self.all_lit else frozenset()

    calc_all = EqualCalc(True)
    calc_none = EqualCalc(False)
    assert calc_all == calc_none
    assert calc_all is not calc_none
    assert (
        len(cached_daylight_by_day(site, (autumn_dst,), zone, calculate=calc_all)[autumn_dst]) == 25
    )
    assert (
        len(cached_daylight_by_day(site, (autumn_dst,), zone, calculate=calc_none)[autumn_dst]) == 0
    )

    # 2. Unhashable callable dataclass works in both cached_daylight_by_day and SharedWork.
    @dataclass(eq=True)
    class UnhashableCalc:
        keep_first: bool

        def __call__(self, _site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
            return frozenset(starts[:1]) if self.keep_first else frozenset()

    unhashable = UnhashableCalc(True)
    with pytest.raises(TypeError):
        hash(unhashable)
    got_unhashable = cached_daylight_by_day(site, (autumn_dst,), zone, calculate=unhashable)
    assert len(got_unhashable[autumn_dst]) == 1

    region = Region(pk=2, tenant_id=1, latitude=52.52, longitude=13.405, timezone=zone, revision=1)
    plant_model = Plant(pk=12, region=region)
    slot = datetime(2026, 10, 26, 5, 50, tzinfo=UTC)
    ws = WeatherSite(
        plant=PlantFacts(site, zone, (), ()),
        facts=PlantMethodFacts(
            pk=22,
            plant=plant_model,
            revision=1,
            latitude=52.52,
            longitude=13.405,
            altitude_m=34.0,
            history_from=date(2026, 10, 20),
        ),
        capacity=PlantCapacity(pk=32, plant=plant_model, revision=1),
        slot=slot,
        mode=Mode.PAID,
        measurement_basis=MeasurementBasis.AC_GENERATION,
    )
    sample = _seed_full_history_summaries(
        slot, date(2026, 10, 24), date(2026, 10, 28), zone, available_at=slot
    )
    monkeypatch.setattr(inputs, "visible_weather_snapshot", lambda *_a, **_kw: sample)
    shared = SharedWork()
    with monkeypatch.context() as patch:
        patch.setattr(assemble, "daylight_starts", unhashable)
        _, sw_a = shared.shared_weather(ws, as_of=slot)
        patch.setattr(assemble, "daylight_starts", UnhashableCalc(False))
        _, sw_b = shared.shared_weather(ws, as_of=slot)
        assert sw_a is not sw_b

    # 3. Closure calculator leaves zero strong reference in _daylight_cache after use.
    class Payload:
        pass

    def run_with_closure() -> weakref.ReferenceType[Payload]:
        box = Payload()
        ref = weakref.ref(box)

        def closure(_site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
            assert box is not None
            return frozenset(starts[:2])

        assert (
            len(cached_daylight_by_day(site, (autumn_dst,), zone, calculate=closure)[autumn_dst])
            == 2
        )
        return ref

    payload_ref = run_with_closure()
    gc.collect()
    assert payload_ref() is None

    # 4. Temporary patch of weather_selection.hours_on during a miss never poisons _daylight_cache
    # because cached_daylight_by_day partitions directly against assemble.hours_on tuples.
    probe_day = date(2026, 8, 15)
    expected_probe = daylight_by_day(site, (probe_day,), zone, calculate=direct_daylight_starts)[
        probe_day
    ]
    assert expected_probe
    with monkeypatch.context() as patch:
        patch.setattr(assemble, "_daylight_cache", type(assemble._daylight_cache)())
        patch.setattr(weather_selection, "hours_on", lambda _d, _z: ())
        during = cached_daylight_by_day(site, (probe_day,), zone)[probe_day]
        assert during == expected_probe
        after = cached_daylight_by_day(site, (probe_day,), zone)[probe_day]
        assert after == expected_probe


def test_history_refusal_validates_lag_and_inputs_before_zero_threshold_early_return() -> None:
    from typing import cast

    site = Site(39.0, 35.0, 1000.0)
    zone = "Europe/Istanbul"
    slot = datetime(2026, 6, 10, 5, 40, tzinfo=UTC)
    first = date(2026, 6, 1)
    target = (date(2026, 6, 10),)
    plant = PlantFacts(site, zone, (), ())
    rows = _seed_full_history_summaries(slot, first, date(2026, 6, 12), zone, available_at=slot)
    meter = hours_on(date(2026, 6, 5), zone)

    with pytest.raises(OverflowError):
        history_refusal(
            plant,
            slot,
            first,
            rows,
            meter,
            target,
            HistoryThresholds(1_000_000_000, 0, 0, 0, 0),
            as_of=slot,
        )

    with pytest.raises(ValueError, match="NaN"):
        history_refusal(
            plant,
            slot,
            first,
            rows,
            meter,
            target,
            HistoryThresholds(cast(int, float("nan")), 0, 0, 0, 0),
            as_of=slot,
        )

    with pytest.raises(OverflowError):
        history_refusal(
            plant,
            slot,
            first,
            rows,
            meter,
            target,
            HistoryThresholds(cast(int, float("inf")), 0, 0, 0, 0),
            as_of=slot,
        )

    invalid_plant = PlantFacts(Site(95.0, 35.0, 1000.0), zone, (), ())
    with pytest.raises(ValueError, match="Invalid site coordinates or altitude"):
        history_refusal(
            invalid_plant,
            slot,
            first,
            rows,
            meter,
            target,
            ZERO_HISTORY_THRESHOLDS,
            as_of=slot,
        )

    # Valid zero-threshold and empty-target calls return None.
    assert (
        history_refusal(plant, slot, first, rows, meter, (), ZERO_HISTORY_THRESHOLDS, as_of=slot)
        is None
    )
    assert (
        history_refusal(
            plant, slot, first, rows, meter, target, ZERO_HISTORY_THRESHOLDS, as_of=slot
        )
        is None
    )
    assert (
        history_refusal(plant, slot, first, (), meter, target, ZERO_HISTORY_THRESHOLDS, as_of=slot)
        is None
    )
    assert (
        history_refusal(plant, slot, first, rows, (), target, ZERO_HISTORY_THRESHOLDS, as_of=slot)
        is None
    )

    sel = select_weather(plant, slot, first, rows, as_of=slot, target_days=target)
    assert sel.first_history_day == first
    assert rows[0].missing(()) == ()
    assert rows[0].complete(frozenset()) is True
    first_digest = sel.digest(zone, up_to=date(2026, 6, 4))
    cached_digest = sel.digest(zone, up_to=date(2026, 6, 4))
    fresh_digest = select_weather(plant, slot, first, rows, as_of=slot, target_days=target).digest(
        zone, up_to=date(2026, 6, 4)
    )
    assert len(first_digest) == 64
    assert first_digest == fresh_digest
    assert cached_digest == fresh_digest
