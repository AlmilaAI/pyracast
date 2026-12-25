from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.fetching import RunOutcome, RunRecord
from pyracast.method_forecasts.gate import EVENING_CYCLE, gate_run, previous_run
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob
from pyracast.method_forecasts.status import issued_arrival_rows
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.plants.models import Plant
from pyracast.update_clock import catch_up_checks, check_deadline, morning_of, window_checks


def _rung(member: Member, reference: datetime, runs: dict[str, Any], members: list[str]) -> str:
    if member.value not in members:
        return "without"
    selected = runs.get(member.value, {}).get("initialised_at")
    if selected == gate_run(member, reference).isoformat():
        return "gate"
    previous = previous_run(member, reference)
    if previous is not None and selected == previous.isoformat():
        return "previous_cycle"
    return "held_older"


def _record_summary(records: list[tuple[datetime, RunRecord]]) -> dict[str, Any]:
    checks = {at for at, _ in records}
    requested = {at for at, row in records if row["requested"]}
    outcomes = {outcome.value: 0 for outcome in RunOutcome}
    for _, row in records:
        outcomes[row["outcome"]] += 1
    outcomes["of"] = len(records)
    return {"requests": {"count": len(requested), "of_checks": len(checks)}, "outcomes": outcomes}


def _clocks(reference: datetime) -> Counter[str]:
    """Past mornings may add clocks of the timetable they ran by."""
    return Counter(
        {at.strftime("%H:%M"): 0 for at in (*window_checks(reference), *catch_up_checks(reference))}
    )


def _horizon(records: list[tuple[datetime, RunRecord]], reference: datetime) -> dict[str, Any]:
    complete_at = _clocks(reference)
    buckets: dict[str, Any] = {
        "of": 0,
        "held_at_first_check": 0,
        "complete_at": complete_at,
        "missing_at_last_check": 0,
        "not_observed": 0,
    }
    by_day: dict[str, list[tuple[datetime, RunRecord]]] = defaultdict(list)
    for at, row in records:
        by_day[row["day"]].append((at, row))
    for day_records in by_day.values():
        day_records.sort(key=lambda item: item[0])
        buckets["of"] += 1
        _, first = day_records[0]
        if first["outcome"] == RunOutcome.HELD:
            buckets["held_at_first_check"] += 1
            continue
        complete = next(
            (
                at
                for at, row in day_records
                if row["outcome"] in (RunOutcome.COMPLETE, RunOutcome.HELD)
            ),
            None,
        )
        if complete is not None:
            complete_at[complete.strftime("%H:%M")] += 1
        elif (
            day_records[-1][0] == catch_up_checks(reference)[-1]
            or day_records[-1][1]["outcome"] == RunOutcome.PERMANENT_GAP
        ):
            buckets["missing_at_last_check"] += 1
        else:
            buckets["not_observed"] += 1
    return buckets


def arrivals(plant: Plant, days: int, now: datetime) -> dict[str, object]:
    last = morning_of(now)
    if check_deadline(last, catch_up_checks(last)[-1]) > now:
        last -= timedelta(days=1)
    references = tuple(last - timedelta(days=offset) for offset in range(days - 1, -1, -1))
    jobs = list(
        MethodSlotJob.objects.filter(plant=plant, slot_at__in=references).values_list(
            "slot_at", flat=True
        )
    )
    checks = list(
        MethodCheck.objects.filter(job__plant=plant, job__slot_at__in=references)
        .order_by("job__slot_at", "check_at")
        .values_list("job__slot_at", "check_at", "runs")
    )
    issues = issued_arrival_rows(plant, references)
    deliveries = list(
        NotificationDelivery.objects.filter(
            status=NotificationDeliveryStatus.SENT,
            method_issue__plant=plant,
            method_issue__reference_at__in=references,
        ).values_list(
            "method_issue__reference_at",
            "method_issue__inputs__target_runs",
            "method_issue__diagnostics__members",
        )
    )
    # Every recorded morning was qualified for Istanbul, where 05:40 UTC is the same date.
    horizons = ("today", "tomorrow", "day_after")
    members: dict[str, object] = {}
    for member in Member:
        gate_records: dict[datetime, list[tuple[datetime, RunRecord]]] = defaultdict(list)
        previous_records: list[tuple[datetime, RunRecord]] = []
        for reference, at, rows in checks:
            gate = gate_run(member, reference).isoformat()
            previous = previous_run(member, reference)
            for row in rows:
                if row["member"] != member.value:
                    continue
                if row["run"] == gate:
                    gate_records[reference].append((at, row))
                elif previous is not None and row["run"] == previous.isoformat():
                    previous_records.append((at, row))
        all_gate = [(at, row) for records in gate_records.values() for at, row in records]
        gate_summary = _record_summary(all_gate)
        per_horizon = {}
        for offset, name in enumerate(horizons):
            totals: dict[str, Any] = {
                "of": 0,
                "held_at_first_check": 0,
                "complete_at": _clocks(last),
                "missing_at_last_check": 0,
                "not_observed": 0,
            }
            for reference, records in gate_records.items():
                day_text = (reference.astimezone(UTC).date() + timedelta(days=offset)).isoformat()
                part = _horizon(
                    [(at, row) for at, row in records if row["day"] == day_text], reference
                )
                for bucket in (
                    "of",
                    "held_at_first_check",
                    "missing_at_last_check",
                    "not_observed",
                ):
                    totals[bucket] += part[bucket]
                totals["complete_at"].update(part["complete_at"])
            per_horizon[name] = totals
        gate_summary["horizons"] = per_horizon
        item: dict[str, object] = {
            "cycle_utc": f"{gate_run(member, last).hour:02d}",
            "gate": gate_summary,
        }
        if member in EVENING_CYCLE:
            item["previous"] = _record_summary(previous_records)
        members[member.value] = item
    rungs = {
        name: {
            member.value: {"of": 0, "gate": 0, "previous_cycle": 0, "held_older": 0, "without": 0}
            for member in Member
        }
        for name in horizons
    }
    seen = set()
    for reference, day, runs, used in issues:
        key = (reference, day)
        offset = (day - reference.astimezone(UTC).date()).days
        if key in seen or offset not in range(3):
            continue
        seen.add(key)
        for member in Member:
            counts = rungs[horizons[offset]][member.value]
            counts["of"] += 1
            counts[_rung(member, reference, runs or {}, used or [])] += 1
    sent = {reference for reference, _, _ in deliveries}
    fallback = {
        reference
        for reference, runs, used in deliveries
        if any(_rung(member, reference, runs or {}, used or []) != "gate" for member in Member)
    }
    return {
        "mornings": {"first": references[0], "last": last, "days": days, "with_job": len(jobs)},
        "members": members,
        "rungs": rungs,
        "emails": {"mornings_sent": len(sent), "with_fallback": len(fallback)},
    }
