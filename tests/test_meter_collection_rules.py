from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta

import pytest

from pyracast.epias import TIMEZONE
from pyracast.metering.collection_models import Fault
from pyracast.metering.directory_reconcile import directory_fault
from pyracast.metering.jobs import day_readings_complete, expected_day_hours
from pyracast.metering.models import EpiasSourceKind
from pyracast.metering.periods import lost_coverage_edition_id
from pyracast.metering.requirements import (
    FeedIdentity,
    fully_withdrawn_from_rows,
    supersedes_generation,
    withdrawn_periods_by_feed,
)
from pyracast.metering.subscriptions import (
    candidate_receipts_from_rows,
    edition_hours_by_day,
    snapshot_hours_from_readings,
)
from pyracast.metering.withdrawal_fallbacks import (
    CandidateReceipt,
    PrivateDaySnapshot,
    WithdrawalSpan,
    day_expected_hours,
    missing_replacement_days,
    withdrawal_fallbacks,
)
from pyracast.method_forecasts.projection_priority import (
    IncomingDay,
    KnownDay,
    _same_kind_correction,
    filter_incoming_day_readings,
    incoming_day_from_readings,
    incoming_eligible_hours,
    restores_settlement,
)
from pyracast.plants.measurements import (
    Measurement,
    merge_configuration_provider_hours,
)


@pytest.mark.parametrize(
    ("matched_ids", "provider_match_key", "expected"),
    [
        ((101,), "40W0000000000014", None),
        ((101,), "", None),
        ((101,), None, None),
        ((), None, Fault.OMITTED),
        ((), "", Fault.OMITTED),
        ((), "   ", Fault.OMITTED),
        ((202,), "", Fault.CONTRADICTION),
        ((202,), None, Fault.CONTRADICTION),
        ((202,), "   ", Fault.CONTRADICTION),
        ((202, 303), "", Fault.AMBIGUOUS),
        ((101, 202), "", Fault.AMBIGUOUS),
        ((101, 202), "40W0000000000014", Fault.AMBIGUOUS),
        ((), "40W0000000000999", Fault.CONTRADICTION),
        ((202, 303), "40W0000000000999", Fault.CONTRADICTION),
        ((202,), "40W0000000000999", Fault.CONTRADICTION),
    ],
)
def test_directory_fault_decision_matrix(
    matched_ids: Sequence[int],
    provider_match_key: str | None,
    expected: Fault | None,
) -> None:
    assert directory_fault("40W0000000000014", 101, matched_ids, provider_match_key) == expected


@pytest.mark.parametrize(
    ("candidate", "current", "admitted", "fully_withdrawn", "expected"),
    [
        (2, 1, True, False, True),
        (2, 1, True, True, False),
        (2, 1, False, False, False),
        (2, 1, False, True, False),
        (1, 1, True, False, False),
        (0, 1, True, False, False),
    ],
)
def test_supersedes_generation_decision_matrix(
    candidate: int,
    current: int,
    admitted: bool,
    fully_withdrawn: bool,
    expected: bool,
) -> None:
    assert (
        supersedes_generation(
            candidate, current, admitted=admitted, fully_withdrawn=fully_withdrawn
        )
        is expected
    )


def test_fully_withdrawn_from_rows_handles_adjoining_overlapping_and_gapped_spans() -> None:
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    mid = start + timedelta(hours=12)
    end = start + timedelta(hours=24)
    rows = [
        # Adjoining spans cover the full period -> fully withdrawn.
        (1, start, end, mid, end),
        (1, start, end, start, mid),
        # Overlapping spans (including a nested span) cover the full period -> fully withdrawn.
        (2, start, end, start, start + timedelta(hours=14)),
        (2, start, end, start + timedelta(hours=2), start + timedelta(hours=10)),
        (2, start, end, start + timedelta(hours=10), end),
        # Gapped spans leave hour 12..13 uncovered -> not fully withdrawn.
        (3, start, end, start, mid),
        (3, start, end, mid + timedelta(hours=1), end),
        # Span starting late leaves hour 0..1 uncovered -> not fully withdrawn.
        (4, start, end, start + timedelta(hours=1), end),
        # Exact single full span -> fully withdrawn.
        (5, start, end, start, end),
    ]
    assert fully_withdrawn_from_rows(rows) == {1, 2, 5}
    assert fully_withdrawn_from_rows([]) == set()


def test_withdrawn_periods_by_feed_keeps_only_periods_with_withdrawals() -> None:
    rt_feed = FeedIdentity("epias", "realtime_generation", "Europe/Istanbul", 101, "v1")
    st_feed = FeedIdentity("epias", "settlement_injection", "Europe/Istanbul", 202, "v1")
    d_withdrawn = date(2026, 10, 10)
    d_clean = date(2026, 10, 11)
    m_start = date(2026, 10, 1)
    m_end = date(2026, 10, 31)

    periods = withdrawn_periods_by_feed(
        [
            (rt_feed, d_withdrawn, d_withdrawn),
            (rt_feed, d_withdrawn, d_withdrawn),
            (st_feed, m_start, m_end),
        ]
    )
    assert (d_withdrawn, d_withdrawn) in periods[rt_feed]
    assert (d_clean, d_clean) not in periods[rt_feed]
    assert periods[st_feed] == frozenset({(m_start, m_end)})
    assert withdrawn_periods_by_feed([]) == {}

    # Skipping a period with no withdrawn edition removes no eligible fallback or replacement job.
    start_w = datetime.combine(d_withdrawn, time.min, TIMEZONE).astimezone(UTC)
    end_w = start_w + timedelta(hours=24)
    start_c = datetime.combine(d_clean, time.min, TIMEZONE).astimezone(UTC)
    as_of = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    w_s1 = CandidateReceipt(
        11, 1, t1, t1, frozenset({d_withdrawn}), {d_withdrawn: _utc_hours(d_withdrawn)}
    )
    w_s2 = CandidateReceipt(
        12, 2, t2, t2, frozenset({d_withdrawn}), {d_withdrawn: _utc_hours(d_withdrawn)}
    )
    c_s1 = CandidateReceipt(21, 3, t1, t1, frozenset({d_clean}), {d_clean: _utc_hours(d_clean)})
    c_s2 = CandidateReceipt(22, 4, t2, t2, frozenset({d_clean}), {d_clean: _utc_hours(d_clean)})
    withdrawals = {2: [WithdrawalSpan(start_w, end_w, as_of)]}

    assert withdrawal_fallbacks(w_s2, [w_s1, w_s2], withdrawals, [], start_w, as_of) == {
        11: frozenset({d_withdrawn})
    }
    assert withdrawal_fallbacks(c_s2, [c_s1, c_s2], withdrawals, [], start_c, as_of) == {}
    assert (
        missing_replacement_days(
            [c_s1, c_s2],
            withdrawals,
            [PrivateDaySnapshot(1, d_clean, 4, True, t2, t2, _utc_hours(d_clean))],
            start_c,
            as_of,
        )
        == {}
    )


def _day_readings(day: date, mwh: str, *, hours: range = range(24)) -> list[dict[str, object]]:
    midnight = datetime.combine(day, time.min, TIMEZONE)
    return [
        {
            "hour": f"{h:02}:00",
            "period_start": (midnight + timedelta(hours=h)).astimezone(UTC).isoformat(),
            "period_end": (midnight + timedelta(hours=h + 1)).astimezone(UTC).isoformat(),
            "total_mwh": mwh,
            "sun_mwh": None,
        }
        for h in hours
    ]


def test_expected_day_hours_and_day_readings_complete() -> None:
    day = date(2026, 10, 15)
    day_start = datetime.combine(day, time.min, TIMEZONE).astimezone(UTC)
    assert len(expected_day_hours(day, day_start)) == 24
    clipped = expected_day_hours(day, day_start + timedelta(hours=18))
    assert clipped == frozenset({f"{h:02}:00" for h in range(18, 24)})
    assert expected_day_hours(day, day_start + timedelta(hours=24)) == frozenset()

    full_rows = [(f"{h:02}:00", "0") for h in range(24)]
    assert day_readings_complete(day, full_rows, day_start)
    # Null value is not complete, whereas zero is valid and complete.
    with_null = [(f"{h:02}:00", None if h == 5 else "1.0") for h in range(24)]
    assert not day_readings_complete(day, with_null, day_start)
    # Missing hour is incomplete.
    assert not day_readings_complete(day, full_rows[:-1], day_start)
    # Clipped private_start day is complete when all hours >= start_bound are present.
    clipped_rows = [(f"{h:02}:00", "1.0") for h in range(18, 24)]
    assert day_readings_complete(day, clipped_rows, day_start + timedelta(hours=18))
    assert not day_readings_complete(day, clipped_rows[1:], day_start + timedelta(hours=18))
    assert not day_readings_complete(day, [], day_start + timedelta(hours=24))


def test_same_kind_correction_decision_matrix() -> None:
    day = date(2026, 10, 15)
    t_old = datetime(2026, 11, 1, 1, 0, tzinfo=UTC)
    t_new = datetime(2026, 11, 2, 1, 0, tzinfo=UTC)
    r_one = _day_readings(day, "1.0")
    r_one_canon = _day_readings(day, "1")
    r_two = _day_readings(day, "2.5")
    r_part = _day_readings(day, "1.0", hours=range(12))

    known_complete = KnownDay(True, 10, t_old, r_one, withdrawn=False)
    known_partial = KnownDay(False, 10, t_old, r_part, withdrawn=False)
    known_withdrawn = KnownDay(True, 10, t_old, r_one, withdrawn=True)
    known_legacy = KnownDay(True, None, t_old, r_one, withdrawn=False)

    # Empty incoming never promotes, even over a withdrawn prior day.
    empty = IncomingDay(False, False, 20, t_new, ())
    assert not _same_kind_correction(known_complete, empty)
    assert not _same_kind_correction(known_withdrawn, empty)

    # Complete period/day with equal readings across different publications stays background.
    equal_new_pub = IncomingDay(True, True, 20, t_new, r_one_canon)
    assert not _same_kind_correction(known_complete, equal_new_pub)

    # Complete day with changed readings (even from an incomplete month) promotes foreground.
    changed_new_pub = IncomingDay(True, True, 20, t_new, r_two)
    assert _same_kind_correction(known_complete, changed_new_pub)

    # Same publication stays background; partial never replaces complete; older never wins.
    assert not _same_kind_correction(known_complete, IncomingDay(True, True, 10, t_new, r_two))
    assert not _same_kind_correction(known_complete, IncomingDay(False, True, 20, t_new, r_part))
    assert not _same_kind_correction(
        KnownDay(True, 10, t_new, r_one, withdrawn=False),
        IncomingDay(True, True, 20, t_old, r_two),
    )
    assert not _same_kind_correction(
        KnownDay(False, 10, t_new, r_part, withdrawn=False),
        IncomingDay(False, True, 20, t_old, _day_readings(day, "2.0", hours=range(12))),
    )

    # Complete upgrades partial even when existing partial hours are equal.
    assert _same_kind_correction(known_partial, equal_new_pub)

    # Withdrawn prior day promotes an independent publication with readings, never the same pub.
    assert _same_kind_correction(known_withdrawn, equal_new_pub)
    assert not _same_kind_correction(known_withdrawn, IncomingDay(True, True, 10, t_new, r_two))
    assert _same_kind_correction(known_withdrawn, IncomingDay(True, True, None, t_new, r_one))

    # Legacy snapshots (publication_id=None) compare readings canonically.
    assert not _same_kind_correction(known_legacy, equal_new_pub)
    assert _same_kind_correction(known_legacy, changed_new_pub)


def test_incoming_day_and_eligible_hours_clip_start_and_exclude_withdrawals_and_nulls() -> None:
    day = date(2026, 10, 15)
    other_day = date(2026, 10, 16)
    day_start = datetime.combine(day, time.min, TIMEZONE).astimezone(UTC)
    clip_start = day_start + timedelta(hours=12)
    day_end = day_start + timedelta(hours=24)
    t_old = datetime(2026, 11, 1, 1, 0, tzinfo=UTC)
    t_new = datetime(2026, 11, 2, 1, 0, tzinfo=UTC)

    # Clipped private_start ignores pre-start differences and evaluates completeness on [12..24).
    pre_clip = _day_readings(day, "9.0", hours=range(0, 12))
    post_clip = _day_readings(day, "2.0", hours=range(12, 24))
    other_rows = _day_readings(other_day, "5.0", hours=range(0, 2))
    clipped_in = incoming_day_from_readings(
        day,
        clip_start,
        [*other_rows, *pre_clip, *post_clip],
        publication_id=20,
        collected_at=t_new,
    )
    assert clipped_in.complete
    assert clipped_in.has_readings
    assert len(clipped_in.readings) == 12
    known_clip = KnownDay(True, None, t_old, _day_readings(day, "2", hours=range(12, 24)), False)
    assert not _same_kind_correction(known_clip, clipped_in)

    # Null total_mwh, reported=False, missing hour key, and incoming withdrawal spans are excluded.
    mixed_rows: list[dict[str, object]] = [
        {
            "period_start": day_start.isoformat(),
            "period_end": (day_start + timedelta(hours=1)).isoformat(),
            "total_mwh": None,
            "sun_mwh": None,
        },
        {
            "hour": "01:00",
            "period_start": (day_start + timedelta(hours=1)).isoformat(),
            "period_end": (day_start + timedelta(hours=2)).isoformat(),
            "total_mwh": "2.5",
            "sun_mwh": None,
            "reported": False,
        },
        *_day_readings(day, "2.5", hours=range(2, 24)),
    ]
    partial_in = incoming_day_from_readings(
        day, day_start, mixed_rows, publication_id=21, collected_at=t_new
    )
    assert not partial_in.complete
    assert partial_in.has_readings

    withdrawn_in = incoming_day_from_readings(
        day,
        day_start,
        mixed_rows,
        publication_id=21,
        collected_at=t_new,
        day_spans=[(day_start, day_end)],
    )
    assert not withdrawn_in.complete
    assert not withdrawn_in.has_readings
    assert withdrawn_in.readings == []

    partial_span = [(day_start + timedelta(hours=2), day_start + timedelta(hours=4))]
    filtered = filter_incoming_day_readings(mixed_rows, day, day_start, partial_span)
    assert len(filtered) == 22

    # incoming_eligible_hours excludes nulls, reported=False, out-of-overlap, and own withdrawals.
    overlap_start = day_start + timedelta(hours=1)
    overlap_end = day_start + timedelta(hours=6)
    eligible = incoming_eligible_hours(
        [*other_rows, *mixed_rows], overlap_start, overlap_end, partial_span
    )
    assert eligible == {day_start + timedelta(hours=4), day_start + timedelta(hours=5)}
    assert incoming_eligible_hours(mixed_rows, day_start, day_end, [(day_start, day_end)]) == set()
    rt = EpiasSourceKind.REALTIME_GENERATION
    assert not restores_settlement(
        {day_start + timedelta(hours=h): rt for h in range(24)},
        incoming_eligible_hours(mixed_rows, day_start, day_end, [(day_start, day_end)]),
    )


def test_merge_configuration_provider_hours_and_restores_settlement() -> None:
    st = EpiasSourceKind.SETTLEMENT_INJECTION
    rt = EpiasSourceKind.REALTIME_GENERATION
    h0 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    h1 = h0 + timedelta(hours=1)
    h2 = h0 + timedelta(hours=2)
    h3 = h0 + timedelta(hours=3)
    rec = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    c1_rows = [
        Measurement(h0, h1, 2.5, "valid", st, None, rec),
        Measurement(h1, h2, 2.5, "valid", st, None, rec),
    ]
    c2_rows = [
        Measurement(h1, h2, 2.0, "valid", rt, None, rec),
        Measurement(h2, h3, 2.0, "valid", rt, None, rec),
    ]
    merged = merge_configuration_provider_hours([c1_rows, c2_rows])
    assert [(m.starts_at, m.source, m.energy_mwh) for m in merged] == [
        (h0, st, 2.5),
        (h1, rt, 2.0),
        (h2, rt, 2.0),
    ]

    kinds = {row.starts_at: row.source for row in merged}
    assert kinds == {h0: st, h1: rt, h2: rt}

    # restores_settlement promotes iff incoming holds an eligible hour currently served by realtime.
    assert restores_settlement(kinds, {h1})
    assert restores_settlement(kinds, {h0, h2})
    assert not restores_settlement(kinds, {h0})
    assert not restores_settlement(kinds, {h3})
    assert not restores_settlement(kinds, set())
    assert not restores_settlement({h0: st, h1: st}, {h0, h1})


def test_lost_coverage_edition_id_decision_matrix() -> None:
    start = datetime(2026, 11, 9, 0, 0, tzinfo=TIMEZONE)
    all_hours = tuple(start + timedelta(hours=h) for h in range(24))
    first_half = all_hours[:12]
    second_half = all_hours[12:]
    full_span = (start.astimezone(UTC), (start + timedelta(hours=24)).astimezone(UTC))
    second_half_span = (
        (start + timedelta(hours=12)).astimezone(UTC),
        (start + timedelta(hours=24)).astimezone(UTC),
    )

    # Complete incoming always fast-paths to None, even over prior editions.
    assert lost_coverage_edition_id(24, all_hours, [(2, all_hours, ())]) is None
    # Empty answer after a complete unwithdrawn edition quarantines against newest lost edition.
    assert lost_coverage_edition_id(24, (), [(2, all_hours, ()), (1, (), ())]) == 2
    # Partial answer dropping unwithdrawn second half quarantines.
    assert lost_coverage_edition_id(24, first_half, [(2, all_hours, ()), (1, first_half, ())]) == 2
    # Partial answer whose missing hours are covered by an effective withdrawal span is allowed.
    assert (
        lost_coverage_edition_id(
            24, first_half, [(2, all_hours, (second_half_span,)), (1, first_half, ())]
        )
        is None
    )
    # Empty answer when all prior editions are empty or fully withdrawn is allowed.
    assert lost_coverage_edition_id(24, (), [(2, all_hours, (full_span,)), (1, (), ())]) is None
    assert lost_coverage_edition_id(24, (), [(1, (), ())]) is None
    # Superset of prior partial hours is allowed; dropping one hour from second half quarantines.
    assert lost_coverage_edition_id(24, all_hours[:13], [(1, first_half, ())]) is None
    assert lost_coverage_edition_id(24, second_half[:-1], [(1, second_half, ())]) == 1


def _utc_hours(day: date, hours: range = range(24)) -> frozenset[datetime]:
    midnight = datetime.combine(day, time.min, TIMEZONE)
    return frozenset((midnight + timedelta(hours=h)).astimezone(UTC) for h in hours)


def test_withdrawal_fallbacks_decision_matrix() -> None:
    d10 = date(2026, 10, 10)
    d11 = date(2026, 10, 11)
    start_d10 = datetime.combine(d10, time.min, TIMEZONE).astimezone(UTC)
    mid_d10 = start_d10 + timedelta(hours=12)
    end_d10 = start_d10 + timedelta(hours=24)
    start_d11 = end_d10
    end_d11 = start_d11 + timedelta(hours=24)
    as_of = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)

    t1 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)

    s1 = CandidateReceipt(
        101, 1, t1, t1, frozenset({d10, d11}), {d10: _utc_hours(d10), d11: _utc_hours(d11)}
    )
    s2 = CandidateReceipt(
        102, 2, t2, t2, frozenset({d10, d11}), {d10: _utc_hours(d10), d11: _utc_hours(d11)}
    )
    s3 = CandidateReceipt(103, 3, t3, t3, frozenset({d10}), {d10: _utc_hours(d10)})

    # Fast path: no effective withdrawal on primary -> empty.
    future_span = WithdrawalSpan(start_d10, end_d10, as_of + timedelta(hours=1))
    assert withdrawal_fallbacks(s2, [s1, s2], {2: [future_span]}, [], start_d10, as_of) == {}

    # Single-day withdrawal selects earlier candidate for d10 only (never ordinary gap d11).
    w_s3_full = WithdrawalSpan(start_d10, end_d10, as_of)
    assert withdrawal_fallbacks(s3, [s1, s2, s3], {3: [w_s3_full]}, [], start_d10, as_of) == {
        102: frozenset({d10})
    }

    # Chained withdrawal S3 -> S2 -> S1: S3 withdrawn all day, S2 withdrawn [00:00, 12:00).
    w_s2_first_half = WithdrawalSpan(start_d10, mid_d10, as_of)
    assert withdrawal_fallbacks(
        s3,
        [s1, s2, s3],
        {3: [w_s3_full], 2: [w_s2_first_half]},
        [],
        start_d10,
        as_of,
    ) == {102: frozenset({d10}), 101: frozenset({d10})}

    # Already covered by subscriber's unwithdrawn private snapshot (including legacy pub=None).
    private_s1 = PrivateDaySnapshot(1, d10, 1, True, t1, t1, _utc_hours(d10))
    private_legacy = PrivateDaySnapshot(2, d10, None, True, t1, t1, _utc_hours(d10))
    private_half_s1 = PrivateDaySnapshot(3, d10, 1, False, t1, t1, _utc_hours(d10, range(12)))
    assert (
        withdrawal_fallbacks(
            s2,
            [s1, s2],
            {2: [WithdrawalSpan(start_d10, end_d10, as_of)]},
            [private_s1],
            start_d10,
            as_of,
        )
        == {}
    )
    assert (
        withdrawal_fallbacks(
            s2,
            [s1, s2],
            {2: [WithdrawalSpan(start_d10, end_d10, as_of)]},
            [private_legacy],
            start_d10,
            as_of,
        )
        == {}
    )
    assert withdrawal_fallbacks(
        s2,
        [s1, s2],
        {2: [WithdrawalSpan(start_d10, end_d10, as_of)]},
        [private_half_s1],
        start_d10,
        as_of,
    ) == {101: frozenset({d10})}

    # Clipped private_start skips pre-start hours both in withdrawal spans and in candidates.
    assert (
        withdrawal_fallbacks(
            s2,
            [s1, s2],
            {2: [WithdrawalSpan(start_d10, mid_d10, as_of)]},
            [],
            mid_d10,
            as_of,
        )
        == {}
    )
    assert withdrawal_fallbacks(
        s2,
        [s1, s2],
        {2: [WithdrawalSpan(mid_d10, end_d10, as_of)]},
        [],
        mid_d10,
        as_of,
    ) == {101: frozenset({d10})}
    assert len(day_expected_hours(d10, mid_d10)) == 12

    # Exhausted candidates (all withdrawn or same publication) -> empty.
    assert (
        withdrawal_fallbacks(
            s2,
            [s1, s2],
            {
                2: [WithdrawalSpan(start_d10, end_d10, as_of)],
                1: [WithdrawalSpan(start_d10, end_d10, as_of)],
            },
            [],
            start_d10,
            as_of,
        )
        == {}
    )

    # Ordinary gap in primary (d11 missing from s3, NOT withdrawn) is never filled by s1/s2.
    assert withdrawal_fallbacks(
        s3,
        [s1, s2, s3],
        {3: [WithdrawalSpan(start_d10, mid_d10, as_of)]},
        [],
        start_d10,
        as_of,
    ) == {102: frozenset({d10})}
    assert start_d11 < end_d11


def test_missing_replacement_days_decision_matrix() -> None:
    d10 = date(2026, 10, 10)
    d11 = date(2026, 10, 11)
    start_d10 = datetime.combine(d10, time.min, TIMEZONE).astimezone(UTC)
    mid_d10 = start_d10 + timedelta(hours=12)
    end_d10 = start_d10 + timedelta(hours=24)
    as_of = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)

    s1 = CandidateReceipt(
        101, 1, t1, t1, frozenset({d10, d11}), {d10: _utc_hours(d10), d11: _utc_hours(d11)}
    )
    s2 = CandidateReceipt(
        102, 2, t2, t2, frozenset({d10, d11}), {d10: _utc_hours(d10), d11: _utc_hours(d11)}
    )
    snap_s1_d10 = PrivateDaySnapshot(1, d10, 1, True, t1, t1, _utc_hours(d10))
    snap_s2_d10 = PrivateDaySnapshot(2, d10, 2, True, t2, t2, _utc_hours(d10))
    snap_legacy = PrivateDaySnapshot(3, d10, None, True, t1, t1, _utc_hours(d10))

    # Skipped equal newer publication S2 replaces withdrawn S1 on d10.
    w_s1_full = WithdrawalSpan(start_d10, end_d10, as_of)
    assert missing_replacement_days(
        [s1, s2], {1: [w_s1_full]}, [snap_s1_d10], start_d10, as_of
    ) == {102: frozenset({d10})}

    # Subscriber already holding unwithdrawn S2 as private winner needs nothing.
    assert (
        missing_replacement_days(
            [s1, s2], {1: [w_s1_full]}, [snap_s1_d10, snap_s2_d10], start_d10, as_of
        )
        == {}
    )

    # Same-publication exclusion: if only S1 exists, no replacement is selected.
    assert missing_replacement_days([s1], {1: [w_s1_full]}, [snap_s1_d10], start_d10, as_of) == {}

    # Already covered by another unwithdrawn private snapshot -> no replacement needed.
    assert (
        missing_replacement_days(
            [s1, s2],
            {2: [WithdrawalSpan(start_d10, mid_d10, as_of)]},
            [snap_s1_d10, snap_s2_d10],
            start_d10,
            as_of,
        )
        == {}
    )

    # Legacy snapshot (publication_id=None) cannot be withdrawn -> empty.
    assert (
        missing_replacement_days([s1, s2], {1: [w_s1_full]}, [snap_legacy], start_d10, as_of) == {}
    )

    # Future withdrawal on S1 is not effective yet -> empty.
    future = WithdrawalSpan(start_d10, end_d10, as_of + timedelta(hours=1))
    assert missing_replacement_days([s1, s2], {1: [future]}, [snap_s1_d10], start_d10, as_of) == {}


def test_chained_partial_withdrawals_are_independent_of_fallback_job_order() -> None:
    d10 = date(2026, 10, 10)
    start_d10 = datetime.combine(d10, time.min, TIMEZONE).astimezone(UTC)
    h6 = start_d10 + timedelta(hours=6)
    h12 = start_d10 + timedelta(hours=12)
    as_of = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    t0 = datetime(2026, 10, 31, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)

    all_hours = _utc_hours(d10)
    s0 = CandidateReceipt(100, 10, t0, t0, frozenset({d10}), {d10: all_hours})
    s1 = CandidateReceipt(101, 1, t1, t1, frozenset({d10}), {d10: all_hours})
    s2 = CandidateReceipt(102, 2, t2, t2, frozenset({d10}), {d10: all_hours})
    s3 = CandidateReceipt(103, 3, t3, t3, frozenset({d10}), {d10: all_hours})

    withdrawals = {
        3: [WithdrawalSpan(start_d10, h12, as_of)],
        2: [WithdrawalSpan(start_d10, h6, as_of)],
    }

    def reader_winners(snaps: Sequence[PrivateDaySnapshot]) -> dict[datetime, int | None]:
        ranked = sorted(
            snaps,
            key=lambda s: (s.complete, s.collected_at, s.available_at, s.snapshot_id),
            reverse=True,
        )
        winner = ranked[0]
        winner_spans = withdrawals.get(winner.publication_id or -1, [])
        chosen: dict[datetime, int | None] = {}
        for snap in ranked:
            own_spans = withdrawals.get(snap.publication_id or -1, [])
            for hour in sorted(snap.hours):
                if any(span.overlaps_hour(hour) for span in own_spans):
                    continue
                if snap is winner or any(span.overlaps_hour(hour) for span in winner_spans):
                    chosen.setdefault(hour, snap.publication_id)
        return chosen

    def simulate_late(order: Sequence[int]) -> tuple[set[int | None], dict[datetime, int | None]]:
        snaps: list[PrivateDaySnapshot] = []
        by_id = {101: s1, 102: s2, 103: s3}
        for step, rid in enumerate(order, start=1):
            cand = by_id[rid]
            if rid != 103:
                needed = withdrawal_fallbacks(
                    s3, [s1, s2, s3], withdrawals, snaps, start_d10, as_of
                )
                if d10 not in needed.get(rid, frozenset()):
                    continue
            snaps.append(
                PrivateDaySnapshot(
                    step, d10, cand.publication_id, True, cand.acquired_at, as_of, all_hours
                )
            )
        assert withdrawal_fallbacks(s3, [s1, s2, s3], withdrawals, snaps, start_d10, as_of) == {}
        return {snap.publication_id for snap in snaps}, reader_winners(snaps)

    # First subscriber projected S1 -> S2 -> S3 in arrival order before withdrawals.
    first_sub_snaps = [
        PrivateDaySnapshot(1, d10, 1, True, t1, t1, all_hours),
        PrivateDaySnapshot(2, d10, 2, True, t2, t2, all_hours),
        PrivateDaySnapshot(3, d10, 3, True, t3, t3, all_hours),
    ]
    expected_winners = reader_winners(first_sub_snaps)
    assert all(expected_winners[h] == 1 for h in _utc_hours(d10, range(0, 6)))
    assert all(expected_winners[h] == 2 for h in _utc_hours(d10, range(6, 12)))
    assert all(expected_winners[h] == 3 for h in _utc_hours(d10, range(12, 24)))
    assert (
        missing_replacement_days([s1, s2, s3], withdrawals, first_sub_snaps, start_d10, as_of) == {}
    )

    # Every execution order for a late subscriber ends with identical hourly winners.
    for order in (
        (103, 102, 101),
        (103, 101, 102),
        (102, 101, 103),
        (101, 102, 103),
        (101, 103, 102),
        (102, 103, 101),
    ):
        pubs, winners = simulate_late(order)
        assert pubs == {1, 2, 3}
        assert winners == expected_winners

    # First subscriber with skipped S2 and lower-ranked unwithdrawn S0 still restores S2.
    first_with_skipped = [
        PrivateDaySnapshot(1, d10, 10, True, t0, t0, all_hours),
        PrivateDaySnapshot(2, d10, 1, True, t1, t1, all_hours),
        PrivateDaySnapshot(3, d10, 3, True, t3, t3, all_hours),
    ]
    chained_with_s1_withdrawn = {
        3: [WithdrawalSpan(start_d10, h12, as_of)],
        2: [WithdrawalSpan(start_d10, h6, as_of)],
        1: [WithdrawalSpan(start_d10, h12, as_of)],
    }
    assert missing_replacement_days(
        [s0, s1, s2, s3], chained_with_s1_withdrawn, first_with_skipped, start_d10, as_of
    ) == {102: frozenset({d10})}
    first_after_restore = [
        *first_with_skipped,
        PrivateDaySnapshot(4, d10, 2, True, t2, as_of, all_hours),
    ]
    assert (
        missing_replacement_days(
            [s0, s1, s2, s3], chained_with_s1_withdrawn, first_after_restore, start_d10, as_of
        )
        == {}
    )

    # A lower-ranked legacy private snapshot (pub=None, collected_at < S1) does not suppress S1,
    # and a withdrawal strictly before private_start needs no replacement.
    older_legacy = PrivateDaySnapshot(9, d10, None, True, t0, t0, all_hours)
    assert withdrawal_fallbacks(
        s2, [s1, s2], {2: [WithdrawalSpan(start_d10, h6, as_of)]}, [older_legacy], start_d10, as_of
    ) == {101: frozenset({d10})}
    assert (
        missing_replacement_days(
            [s1, s2],
            {2: [WithdrawalSpan(start_d10, h6, as_of)]},
            [PrivateDaySnapshot(10, d10, 2, True, t2, t2, _utc_hours(d10, range(6, 24)))],
            h6,
            as_of,
        )
        == {}
    )

    # A fully withdrawn non-winner private snapshot contributes no coverage.
    full_s1_withdrawn = {
        3: [WithdrawalSpan(start_d10, h12, as_of)],
        1: [WithdrawalSpan(start_d10, start_d10 + timedelta(hours=24), as_of)],
    }
    assert withdrawal_fallbacks(
        s3,
        [s1, s2, s3],
        full_s1_withdrawn,
        [
            PrivateDaySnapshot(1, d10, 1, True, t1, t1, all_hours),
            PrivateDaySnapshot(3, d10, 3, True, t3, t3, all_hours),
        ],
        start_d10,
        as_of,
    ) == {102: frozenset({d10})}


def test_candidate_receipt_and_snapshot_reading_decoders() -> None:
    d10 = date(2026, 10, 10)
    start_d10 = datetime.combine(d10, time.min, TIMEZONE).astimezone(UTC)
    t1 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    mixed: list[dict[str, object]] = [
        {
            "hour": "00:00",
            "period_start": start_d10.isoformat(),
            "period_end": (start_d10 + timedelta(hours=1)).isoformat(),
            "total_mwh": None,
        },
        {
            "hour": "01:00",
            "period_start": (start_d10 + timedelta(hours=1)).isoformat(),
            "period_end": (start_d10 + timedelta(hours=2)).isoformat(),
            "total_mwh": "2.0",
            "reported": False,
        },
        *_day_readings(d10, "1.5", hours=range(2, 24)),
    ]
    assert edition_hours_by_day(mixed) == {d10: _utc_hours(d10, range(2, 24))}
    full_readings = _day_readings(d10, "1.5")
    cands, by_ed = candidate_receipts_from_rows(
        [
            (102, 50, 500, t2, t2, full_readings),
            (101, 50, 500, t1, t1, full_readings),
            (103, None, 501, t2, t2, full_readings),
            (104, 51, None, t2, t2, full_readings),
        ],
        start_d10,
    )
    assert [c.receipt_id for c in cands] == [102]
    assert set(by_ed) == {50}
    assert d10 in cands[0].complete_days
    assert snapshot_hours_from_readings(mixed, d10) == _utc_hours(d10, range(2, 24))
    assert snapshot_hours_from_readings(None, d10) == frozenset()
