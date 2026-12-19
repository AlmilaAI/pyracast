from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ISTANBUL = ZoneInfo("Europe/Istanbul")
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class WithdrawalSpan:
    starts_at: datetime
    ends_at: datetime
    effective_at: datetime

    def overlaps_hour(self, hour_start: datetime) -> bool:
        return self.starts_at < hour_start + HOUR and self.ends_at > hour_start


@dataclass(frozen=True, slots=True)
class CandidateReceipt:
    receipt_id: int
    publication_id: int
    acquired_at: datetime
    recorded_at: datetime
    complete_days: frozenset[date]
    hours_by_day: Mapping[date, frozenset[datetime]]


@dataclass(frozen=True, slots=True)
class PrivateDaySnapshot:
    snapshot_id: int
    target_date: date
    publication_id: int | None
    complete: bool
    collected_at: datetime
    available_at: datetime
    hours: frozenset[datetime]


def day_expected_hours(
    day: date, private_start_utc: datetime, zone: ZoneInfo = ISTANBUL
) -> frozenset[datetime]:
    start_utc = datetime.combine(day, time.min, zone).astimezone(UTC)
    end_utc = datetime.combine(day + DAY, time.min, zone).astimezone(UTC)
    hours: set[datetime] = set()
    hour = start_utc
    while hour < end_utc:
        if hour >= private_start_utc:
            hours.add(hour)
        hour += HOUR
    return frozenset(hours)


def _effective_spans(
    publication_id: int | None,
    withdrawals_by_publication: Mapping[int, Sequence[WithdrawalSpan]],
    as_of: datetime,
) -> tuple[WithdrawalSpan, ...]:
    if publication_id is None:
        return ()
    return tuple(
        span
        for span in withdrawals_by_publication.get(publication_id, ())
        if span.effective_at <= as_of
    )


def _unwithdrawn_hours(
    hours: Collection[datetime],
    spans: Sequence[WithdrawalSpan],
    private_start_utc: datetime,
) -> frozenset[datetime]:
    result: set[datetime] = set()
    for hour in hours:
        utc_hour = hour.astimezone(UTC)
        if utc_hour < private_start_utc:
            continue
        if spans and any(span.overlaps_hour(utc_hour) for span in spans):
            continue
        result.add(utc_hour)
    return frozenset(result)


def _span_days(spans: Sequence[WithdrawalSpan], zone: ZoneInfo) -> list[date]:
    days: set[date] = set()
    for span in spans:
        day = span.starts_at.astimezone(zone).date()
        last = (span.ends_at - timedelta(microseconds=1)).astimezone(zone).date()
        while day <= last:
            days.add(day)
            day += DAY
    return sorted(days)


def _withdrawn_hours_on_day(
    day: date,
    withdrawn_spans: Sequence[WithdrawalSpan],
    private_start_utc: datetime,
    zone: ZoneInfo,
) -> set[datetime]:
    expected = day_expected_hours(day, private_start_utc, zone)
    return {hour for hour in expected if any(span.overlaps_hour(hour) for span in withdrawn_spans)}


def _select_candidates_for_day(
    day: date,
    excluded_publication_id: int,
    withdrawn_hours: set[datetime],
    private_snaps_on_day: Sequence[PrivateDaySnapshot],
    candidates: Sequence[CandidateReceipt],
    withdrawals_by_publication: Mapping[int, Sequence[WithdrawalSpan]],
    private_start_utc: datetime,
    as_of: datetime,
    selected: dict[int, set[date]],
) -> None:
    def cand_rank(cand: CandidateReceipt) -> tuple[bool, datetime, datetime, int]:
        return (day in cand.complete_days, cand.acquired_at, cand.recorded_at, cand.receipt_id)

    ranked = sorted(
        (cand for cand in candidates if cand.publication_id != excluded_publication_id),
        key=cand_rank,
        reverse=True,
    )
    if not ranked:
        return

    rank_by_pub: dict[int, tuple[bool, datetime, datetime, int]] = {}
    for cand in ranked:
        rank_by_pub.setdefault(cand.publication_id, cand_rank(cand))

    private_coverage: list[tuple[PrivateDaySnapshot, frozenset[datetime]]] = []
    for snap in private_snaps_on_day:
        if snap.publication_id == excluded_publication_id:
            continue
        snap_spans = _effective_spans(snap.publication_id, withdrawals_by_publication, as_of)
        hours = _unwithdrawn_hours(snap.hours, snap_spans, private_start_utc)
        if hours:
            private_coverage.append((snap, hours))

    def privately_covered_at_or_above(
        cand: CandidateReceipt, rank: tuple[bool, datetime, datetime, int]
    ) -> set[datetime]:
        covered: set[datetime] = set()
        for snap, hours in private_coverage:
            if snap.publication_id == cand.publication_id:
                covered |= hours
            elif snap.publication_id is not None and snap.publication_id in rank_by_pub:
                if rank_by_pub[snap.publication_id] >= rank:
                    covered |= hours
            elif (snap.complete, snap.collected_at) >= (
                day in cand.complete_days,
                cand.acquired_at,
            ):
                covered |= hours
        return covered

    uncovered = set(withdrawn_hours)
    for cand in ranked:
        if not uncovered:
            break
        cand_spans = _effective_spans(cand.publication_id, withdrawals_by_publication, as_of)
        cand_hours = _unwithdrawn_hours(
            cand.hours_by_day.get(day, ()), cand_spans, private_start_utc
        )
        supplied = cand_hours & uncovered
        if not supplied:
            continue
        if supplied - privately_covered_at_or_above(cand, cand_rank(cand)):
            selected.setdefault(cand.receipt_id, set()).add(day)
        uncovered -= supplied


def withdrawal_fallbacks(
    primary: CandidateReceipt,
    candidates: Sequence[CandidateReceipt],
    withdrawals_by_publication: Mapping[int, Sequence[WithdrawalSpan]],
    private_snapshots: Sequence[PrivateDaySnapshot],
    private_start_utc: datetime,
    as_of: datetime,
    *,
    zone: ZoneInfo = ISTANBUL,
) -> dict[int, frozenset[date]]:
    primary_spans = _effective_spans(primary.publication_id, withdrawals_by_publication, as_of)
    if not primary_spans:
        return {}
    snaps_by_day: dict[date, list[PrivateDaySnapshot]] = {}
    for snap in private_snapshots:
        snaps_by_day.setdefault(snap.target_date, []).append(snap)
    selected: dict[int, set[date]] = {}
    for day in _span_days(primary_spans, zone):
        withdrawn_hours = _withdrawn_hours_on_day(day, primary_spans, private_start_utc, zone)
        if not withdrawn_hours:
            continue
        _select_candidates_for_day(
            day,
            primary.publication_id,
            withdrawn_hours,
            snaps_by_day.get(day, ()),
            candidates,
            withdrawals_by_publication,
            private_start_utc,
            as_of,
            selected,
        )
    return {receipt_id: frozenset(days) for receipt_id, days in selected.items()}


def missing_replacement_days(
    candidates: Sequence[CandidateReceipt],
    withdrawals_by_publication: Mapping[int, Sequence[WithdrawalSpan]],
    private_snapshots: Sequence[PrivateDaySnapshot],
    private_start_utc: datetime,
    as_of: datetime,
    *,
    zone: ZoneInfo = ISTANBUL,
) -> dict[int, frozenset[date]]:
    snaps_by_day: dict[date, list[PrivateDaySnapshot]] = {}
    for snap in private_snapshots:
        snaps_by_day.setdefault(snap.target_date, []).append(snap)
    selected: dict[int, set[date]] = {}
    for day in sorted(snaps_by_day):
        day_snaps = snaps_by_day[day]
        winner = max(
            day_snaps,
            key=lambda snap: (
                snap.complete,
                snap.collected_at,
                snap.available_at,
                snap.snapshot_id,
            ),
        )
        if winner.publication_id is None:
            continue
        winner_spans = _effective_spans(winner.publication_id, withdrawals_by_publication, as_of)
        if not winner_spans:
            continue
        withdrawn_hours = _withdrawn_hours_on_day(day, winner_spans, private_start_utc, zone)
        if not withdrawn_hours:
            continue
        _select_candidates_for_day(
            day,
            winner.publication_id,
            withdrawn_hours,
            day_snaps,
            candidates,
            withdrawals_by_publication,
            private_start_utc,
            as_of,
            selected,
        )
    return {receipt_id: frozenset(days) for receipt_id, days in selected.items()}
