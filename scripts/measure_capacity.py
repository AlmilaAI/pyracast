"""Measure queue and lease overhead with simulated exchanges on a local PostgreSQL database."""

import argparse
import json
import os
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from math import ceil
from typing import Any, ClassVar

import django
from django.db import connection, models, transaction
from django.utils import timezone

if __name__ == "__main__":
    os.environ["DJANGO_SETTINGS_MODULE"] = "pyracast.settings"
    django.setup()


class Work(models.Model):
    objects: ClassVar[models.Manager[Work]] = models.Manager()
    workspace = models.IntegerField()
    plant = models.IntegerField()
    tier = models.CharField(max_length=24)
    internal = models.BooleanField()
    status = models.CharField(max_length=16, default="pending")
    attempts = models.IntegerField(default=0)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "capacity"
        managed = False
        db_table = "capacity_work"


@dataclass(frozen=True)
class Timing:
    item: Work
    started: float
    ended: float


def exchange(work: Work, delay: float) -> Timing:
    start = time.perf_counter()
    time.sleep(delay)
    return Timing(work, start, time.perf_counter())


def workload(profile: str, workspaces: int, plants: int) -> list[Work]:
    mail = profile == "mail"
    jobs = [
        Work(
            workspace=w,
            plant=p,
            tier=("forecast" if mail else "morning") if w < workspaces else "internal",
            internal=w == workspaces,
        )
        for w in range(1, workspaces + 1)
        for p in range(1, plants + 1)
    ]
    for tier in ("security", "notice") if mail else ("closing", "import", "point", "retrospective"):
        jobs.extend(
            Work(workspace=w, plant=w, tier=tier, internal=False)
            for w in range(1, workspaces)
            for _ in range(2 if tier == "point" else 1)
        )
    return jobs


def latency(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        f"p{p}" if p < 100 else "max": round(1000 * ordered[ceil(len(samples) * p / 100) - 1], 3)
        for p in (50, 95, 100)
    }


def fairness(turns: list[int]) -> float:
    # Missing participants in the first round count as zero turns.
    counts = Counter(dict.fromkeys(turns, 0))
    counts.update(turns[: len(counts)])
    return min(counts.values()) / max(counts.values())


def report(
    timings: list[Timing], start: float, dispatch: float, completed: float
) -> dict[str, Any]:
    tiers: dict[str, list[float]] = defaultdict(list)
    changes = []
    for timing in timings:
        tiers[timing.item.tier].append(timing.started - start)
        changes.extend([(timing.started, 1), (timing.ended, -1)])
    peak = active = 0
    for _, change in sorted(changes):
        active += change
        peak = max(peak, active)
    internal = sum(t.item.internal for t in timings)
    rate = 60 / (completed - start)
    result: dict[str, Any] = {
        "concurrency": peak,
        "ordinary": len(timings) - internal,
        "internal": internal,
        "latency_ms": latency([row.started - start for row in timings]),
        "latency_by_tier_ms": {name: latency(items) for name, items in tiers.items()},
        "saturation_per_minute": len(timings) * rate,
        "dispatch_per_minute": 60 * len(timings) / (dispatch - start),
        "claims_per_minute": 60 * len(timings) / (timings[-1].started - start),
        "per_minute": {name: len(items) * rate for name, items in tiers.items()},
        "by_workspace_type": {
            name: {
                "completed_per_minute": count * rate,
                "dispatched_per_minute": 60 * count / (dispatch - start),
                "claimed_per_minute": 60 * count / (timings[-1].started - start),
                "latency_ms": latency(
                    [t.started - start for t in timings if t.item.internal == flag]
                ),
            }
            for name, flag, count in (
                ("ordinary", False, len(timings) - internal),
                ("internal", True, internal),
            )
        },
        "deadline_misses": sum(
            t.ended - start > 900 for t in timings if t.item.tier in {"morning", "closing"}
        ),
        "bottleneck": "exchange"
        if sum(t.ended - t.started for t in timings) > 0.5 * (completed - start)
        else "database",
    }
    if "morning" in tiers:
        result["workspace_fairness"] = fairness(
            [t.item.workspace for t in timings if t.item.tier == "morning"]
        )
        result["point_fairness"] = fairness(
            [t.item.plant for t in timings if t.item.tier == "point"]
        )
    return result


def drain(
    profile: str, jobs: list[Work], threads: int, delay: int, cooldown: int
) -> dict[str, Any]:
    from pyracast.accounts.fairness import advance_turn, select_fair_ids
    from pyracast.background.deadlines import LEASE, PUBLISH_BATCH
    from pyracast.background.lease import take

    Work.objects.bulk_create(jobs)
    tiers = (
        ("security", "notice", "forecast", "internal")
        if profile == "mail"
        else ("closing", "morning", "import", "point", "retrospective", "internal")
    )
    timings = []
    start = time.perf_counter()
    published = 0.0
    with ThreadPoolExecutor(max_workers=threads) as pool:
        for tier in tiers:
            rows = Work.objects.filter(tier=tier, status="pending")
            scope = "capacity:" + tier
            while True:
                before = time.perf_counter()
                ids = select_fair_ids(
                    scope,
                    rows,
                    tenant_field="workspace",
                    plant_field="plant",
                    limit=PUBLISH_BATCH,
                    order=("pk",),
                )
                published += time.perf_counter() - before
                if not ids:
                    break
                for index in range(0, len(ids), threads):
                    batch = ids[index : index + threads]
                    pending = []
                    for pk in batch:
                        with transaction.atomic():
                            row = rows.select_for_update(skip_locked=True).get(pk=pk)
                            now = timezone.now()
                            take(row, "running", now, LEASE)
                            row.save()
                            advance_turn(
                                scope,
                                workspace_id=row.workspace,
                                item_id=row.plant,
                                is_internal=row.internal,
                                now=now,
                            )
                        pending.append(pool.submit(exchange, row, delay / 1000))
                    for future in pending:
                        sample = future.result()
                        Work.objects.filter(
                            pk=sample.item.pk, lease_token=sample.item.lease_token
                        ).update(status="done", lease_token=None, lease_expires_at=None)
                        timings.append(sample)
                    if tier == "closing" and cooldown:
                        time.sleep(cooldown / 1000)
                        cooldown = 0
    return report(timings, start, start + published, time.perf_counter())


def measure(
    *,
    profile: str,
    workspaces: int,
    plants: int,
    threads: int,
    provider_ms: int,
    smtp_ms: int,
    cooldown_ms: int,
) -> dict[str, dict[str, Any]]:
    if min(threads, plants, workspaces - 1) < 1 or min(provider_ms, smtp_ms, cooldown_ms) < 0:
        raise ValueError("Use at least two workspaces, positive sizes and nonnegative delays.")
    profiles = ("service", "mail") if profile == "all" else (profile,)
    # Both tables shadow only this connection. A benchmark never changes a real service turn.
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE TEMP TABLE accounts_servicecursor (LIKE accounts_servicecursor INCLUDING ALL)"
        )
        cursor.execute("""CREATE TEMP TABLE capacity_work (
            id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            workspace integer, plant integer,
            tier text, internal boolean, status text, attempts integer, lease_token uuid,
            lease_expires_at timestamptz)""")
    try:
        return {
            name: drain(
                name,
                workload(name, workspaces, plants),
                threads,
                provider_ms if name == "service" else smtp_ms,
                cooldown_ms,
            )
            for name in profiles
        }
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE pg_temp.capacity_work, pg_temp.accounts_servicecursor")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=["service", "mail", "all"], default="all")
    parser.add_argument("--json", action="store_true")
    for key, value in {
        "workspaces": 4,
        "plants": 5,
        "threads": 1,
        "provider-ms": 20,
        "smtp-ms": 10,
        "cooldown-ms": 0,
    }.items():
        parser.add_argument("--" + key, type=int, default=value)
    args = vars(parser.parse_args())
    machine = args.pop("json")
    result = measure(**args)
    if machine:
        print(json.dumps(result))
    else:
        for lane, values in result.items():
            print(lane)
            for key, value in values.items():
                print(f"  {key} = {value}")


if __name__ == "__main__":
    main()
