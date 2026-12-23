import time
from collections.abc import Iterator, Sequence
from dataclasses import asdict
from datetime import date, datetime

from django.core.management.base import CommandError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.hosted_weather.models import HostedRun
from pyracast.metering.models import EpiasSnapshot, MeterEdition, MeterWithdrawal
from pyracast.plants.capacity import latest_capacity
from pyracast.plants.measurements import MeterHourPolicy
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.morning_work import morning_phase

from .inputs import (
    Prepared,
    latest_site_facts,
    pinned_ids,
    recorded_call,
    recorded_inputs_match,
)
from .models import MethodCheck, MethodSlotJob, RetrospectiveUnit, SlotStatus, UnitStatus
from .retrospective import Slot, issue_keys, latest_facts
from .retrospective_runtime import compute_retrospective
from .version_comparison import ERROR_COMPARISON


def issued_arrival_rows(
    plant: Plant, references: Sequence[datetime]
) -> list[tuple[datetime, date, dict[str, dict[str, object]] | None, list[str] | None]]:
    return list(
        MethodIssue.objects.filter(
            plant=plant,
            reference_at__in=references,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        )
        .order_by("reference_at", "target_date", "slot_at")
        .values_list("reference_at", "target_date", "inputs__target_runs", "diagnostics__members")
    )


def regions_with_weather_key_refusal(since: datetime) -> QuerySet[MethodIssue, int]:
    live = MethodIssue.objects.filter(origin=MethodIssueOrigin.LIVE)
    latest_reference = (
        live.filter(plant_id=OuterRef("plant_id"))
        .order_by("-reference_at")
        .values("reference_at")[:1]
    )
    issue_refusals = live.filter(
        reference_at=Subquery(latest_reference),
        issued_at__gte=since,
        inputs__provider_outcomes__access__in=(
            "provider_access_denied",
            "provider_authentication_failed",
            "provider_quota_exceeded",
            "stale_credential_generation",
            "admission_paused",
        ),
    ).values_list("plant__region_id", flat=True)
    jobs = MethodSlotJob.objects.filter(
        morning_phase(), status__in=(SlotStatus.SUCCEEDED, SlotStatus.FAILED)
    )
    latest_job = (
        jobs.filter(plant_id=OuterRef("plant_id")).order_by("-slot_at").values("slot_at")[:1]
    )
    job_refusals = jobs.filter(
        slot_at=Subquery(latest_job),
        key_refused=True,
        finished_at__gte=since,
    ).values_list("plant__region_id", flat=True)
    return issue_refusals.union(job_refusals)


def _issue(row: MethodIssue) -> dict[str, object]:
    return {
        "version": row.version,
        "target_date": row.target_date,
        "slot_at": row.slot_at,
        "issued_at": row.issued_at,
        "status": row.status,
        "mode": row.mode,
        "origin": row.origin,
        "members": row.diagnostics.get("members", []),
        "runs": row.inputs.get("target_runs", {}),
        "energy_mwh": row.payloads["60"]["energy_mwh"] if row.payloads is not None else None,
        "compute_seconds": row.diagnostics.get("compute_seconds"),
        "error_comparison": row.diagnostics.get(ERROR_COMPARISON),
    }


def status(plant: Plant, limit: int) -> dict[str, object]:
    capacity = latest_capacity(plant.pk)
    latest = latest_site_facts(plant.pk, plant.region)
    jobs = list(
        MethodSlotJob.objects.filter(plant=plant)
        .order_by("-slot_at")[:limit]
        .values("id", "slot_at", "phase", "status", "attempts", "started_check_at", "last_error")
    )
    issues: dict[datetime, list[dict[str, object]]] = {}
    for row in MethodIssue.objects.filter(
        plant=plant,
        origin__in=(MethodIssueOrigin.LIVE, MethodIssueOrigin.SHADOW),
        reference_at__in=[job["slot_at"] for job in jobs],
    ).order_by("slot_at", "version", "target_date"):
        issues.setdefault(row.reference_at, []).append(_issue(row))
    checks: dict[int, list[dict[str, object]]] = {}
    for check in (
        MethodCheck.objects.filter(job_id__in=[job["id"] for job in jobs])
        .order_by("check_at")
        .values(
            "job_id",
            "check_at",
            "started_at",
            "finished_at",
            "runs",
            "issued",
            "late_days",
            "meter_day_complete",
        )
    ):
        checks.setdefault(check["job_id"], []).append(
            {key: value for key, value in check.items() if key != "job_id"}
        )
    return {
        "capacity_revision": capacity.revision if capacity is not None else None,
        "facts_revision": latest.revision if latest is not None else None,
        "slots": [
            {
                **job,
                "issues": issues.get(job["slot_at"], []),
                "checks": checks.get(job["id"], []),
            }
            for job in jobs
        ],
    }


def export_inputs(
    plant: Plant, slot: datetime, *, origin: MethodIssueOrigin = MethodIssueOrigin.LIVE
) -> dict[str, object]:
    rows = (
        MethodIssue.objects.filter(
            plant=plant, slot_at=slot, origin=origin, inputs__has_key="as_of"
        )
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("target_date", "version")
    )
    groups: dict[tuple[str, ...], list[MethodIssue]] = {}
    for row in rows:
        groups.setdefault(tuple(row.inputs.get("target_days", ())), []).append(row)
    if not groups:
        raise CommandError("No replayable inputs were recorded for this slot.", returncode=2)
    calls = [_replay(group) for group in groups.values()]
    return {"digests_equal": all(call["digests_equal"] for call in calls), "calls": calls}


def _replay(rows: Sequence[MethodIssue]) -> dict[str, object]:
    issue = rows[0]
    call = recorded_call(issue)
    replay = call.prepare()
    weather = HostedRun.objects.filter(pk__in=pinned_ids(issue.inputs["weather_ids"])).order_by(
        "pk"
    )
    configuration = issue.configuration
    return {
        "target_days": replay.inputs.target_days,
        "inputs": asdict(replay.inputs),
        "meter_evidence": _meter_evidence(replay, call.window.cutoff),
        "weather_availability": _weather_availability(pinned_ids(replay.manifest["weather_ids"])),
        "pins": issue.inputs,
        "revisions": {
            "configuration": (configuration.pk, configuration.revision, configuration.created_at)
            if configuration
            else None,
            "facts": (issue.facts_id, issue.facts.revision, issue.facts.recorded_at),
            "capacity": (issue.capacity_id, issue.capacity.revision, issue.capacity.recorded_at),
        },
        "units": {
            "energy_mwh": "MWh",
            "ghi_wm2": "W/m²",
            "dni_wm2": "W/m²",
            "dhi_wm2": "W/m²",
            "temperature_c": "°C",
            "wind_speed_ms": "m/s",
            "altitude_m": "m",
            "dc_mw": "MW",
            "latitude": "degrees north",
            "longitude": "degrees east",
            "dc_share": "fraction",
            "gcr": "fraction",
            "gamma_pdc": "1/K",
            "u_c": "W/(m² K)",
            "u_v": "W/(m² K)/(m/s)",
            "export_limit_mw": "MW",
            "tilt": "degrees",
            "azimuth": "degrees clockwise from north",
            "axis_azimuth": "degrees clockwise from north",
            "max_angle": "degrees",
        },
        "meter_sources": [
            {
                "start": row.starts_at,
                "end": row.ends_at,
                "observation": row.pk,
                "snapshot": row.snapshot.pk if row.snapshot else None,
                "available_at": row.snapshot.available_at if row.snapshot else row.recorded_at,
                "recorded_at": row.recorded_at,
                "energy_mwh": row.energy_mwh,
                "quality": row.quality,
            }
            for row in replay.meter_sources
        ],
        "weather_sources": list(
            weather.values(
                "id",
                "version",
                "model",
                "kind",
                "first_hour",
                "sha256",
                "fetched_at",
                "availability__available_at",
                "withdrawal__withdrawn_at",
                "evidence__received_at",
                "evidence__contract_sha256",
                "evidence__ghi_mask",
                "evidence__dni_mask",
                "evidence__dhi_mask",
                "evidence__temperature_2m_mask",
                "evidence__wind_speed_10m_mask",
            )
        ),
        "digests_equal": all(recorded_inputs_match(row, replay) for row in rows),
    }


def _meter_evidence(replay: Prepared, cutoff: datetime) -> dict[str, object]:
    manifest = replay.manifest
    snapshots = pinned_ids(manifest["meter_snapshot_ids"])
    withdrawals = pinned_ids(manifest.get("meter_withdrawal_ids", []))
    sources = list(
        EpiasSnapshot.objects.filter(pk__in=snapshots)
        .select_related("meter_publication")
        .defer("raw_payload")
        .order_by("pk")
    )
    edition_ids = {
        source.meter_publication.edition_id for source in sources if source.meter_publication
    }
    editions = {
        row["id"]: row
        for row in MeterEdition.objects.filter(pk__in=edition_ids).order_by("pk").values()
    }
    lineage = {}
    for snapshot in sources:
        publication = snapshot.meter_publication
        edition: dict[str, object] = dict(editions[publication.edition_id]) if publication else {}
        lineage[snapshot.pk] = {
            "snapshot_id": snapshot.pk,
            "publication_id": snapshot.meter_publication_id,
            "published_at": publication.available_at if publication else None,
            "edition_id": edition.get("id"),
            "edition_key": edition.get("edition_key"),
            "supplied_revision": edition.get("supplied_revision"),
            "content_sha256": edition.get("content_sha256", snapshot.content_sha256),
            "normalization_contract": snapshot.normalization_policy,
            "receipt_id": publication.receipt_id if publication else None,
            "acquired_at": snapshot.collected_at,
            "available_at": snapshot.available_at,
        }
    intervals = []
    observations: set[int] = set()
    for row in replay.meter_sources:
        ids = (row.pk,) if row.pk is not None else row.observation_ids
        observations.update(ids)
        intervals.append(
            {
                "starts_at": row.starts_at,
                "ends_at": row.ends_at,
                "energy_mwh": row.energy_mwh,
                "unit": "MWh",
                "missing": False,
                "source": row.source,
                "quality": row.quality,
                "available_at": row.recorded_at,
                "observation_id": row.pk,
                "observation_ids": ids,
                **(lineage[row.snapshot.pk] if row.snapshot else {}),
            }
        )
    return {
        "cutoff": cutoff,
        "meter_known_by": manifest.get("meter_known_by", cutoff),
        "meter_policy": manifest.get("meter_policy", MeterHourPolicy.WHOLE_HOURS.value),
        "measurement_selection_policy": manifest["measurement_selection_policy"],
        "meter_sha256": manifest["meter_sha256"],
        "meter_snapshot_ids": snapshots,
        "meter_withdrawal_ids": withdrawals,
        "intervals": intervals,
        "editions": list(editions.values()),
        "snapshots": [
            {
                **lineage[source.pk],
                "target_date": source.target_date,
                "readings": source.readings,
                "complete": source.complete,
                "source": source.source_kind,
                "unit": "MWh",
            }
            for source in sources
        ],
        "observations": [
            {**row, "energy_mwh": float(row["energy_mwh"])}
            for row in ProductionObservation.objects.filter(pk__in=observations)
            .order_by("pk")
            .values("id", "starts_at", "ends_at", "energy_mwh", "created_at", "quality", "source")
        ],
        "withdrawals": list(
            MeterWithdrawal.objects.filter(pk__in=withdrawals).order_by("pk").values()
        ),
    }


def _weather_availability(ids: list[int]) -> list[dict[str, object]]:
    units = {
        "ghi": "W/m²",
        "dni": "W/m²",
        "dhi": "W/m²",
        "temperature_2m": "°C",
        "wind_speed_10m": "m/s",
    }
    return [
        {
            "id": run.pk,
            "model": run.model,
            "kind": run.kind,
            "version": run.version,
            "first_hour": run.first_hour,
            "run_time": run.run_time,
            "sha256": run.sha256,
            "available_at": run.availability.available_at,
            "fetched_at": run.fetched_at,
            "contract_version": run.evidence.contract_version,
            "contract_sha256": run.evidence.contract_sha256,
            "units": units,
            "missing": {key: [v is None for v in getattr(run, key)] for key in units},
            "values": {key: getattr(run, key) for key in units},
        }
        for run in HostedRun.objects.filter(pk__in=ids)
        .select_related("availability", "evidence")
        .defer("request")
        .order_by("pk")
    ]


def _line(
    slot: Slot,
    row: MethodIssue | None,
    missing_reason: str | None,
    inputs: object,
    digests_equal: object = None,
) -> dict[str, object]:
    return {
        "target_date": slot.target_date,
        "slot_at": slot.slot_at,
        "status": row.status if row is not None else missing_reason,
        "inputs": inputs,
        "recorded": row.inputs if row is not None else None,
        "steps": row.steps if row is not None else None,
        "diagnostics": row.diagnostics if row is not None else None,
        "digests_equal": digests_equal,
    }


def _stored_lines(plant: Plant, slots: Sequence[Slot]) -> Iterator[dict[str, object]]:
    updates = [slot.slot_at for slot in slots]
    rows = {
        Slot(row.target_date, row.slot_at): row
        for row in issue_keys(plant)
        .filter(origin=MethodIssueOrigin.RETROSPECTIVE, slot_at__in=updates)
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
    }
    reasons: dict[Slot, str | None] = {}
    for day, update, reason in (
        RetrospectiveUnit.objects.filter(
            request__plant=plant, status=UnitStatus.DONE, slot_at__in=updates
        )
        .order_by("-finished_at", "-pk")
        .values_list("target_date", "slot_at", "reason")
    ):
        reasons.setdefault(Slot(day, update), reason or None)
    for slot in slots:
        row = rows.get(slot)
        if row is None:
            yield _line(slot, None, reasons.get(slot), None)
        else:
            row.facts.plant = plant
            replay = recorded_call(row).prepare()
            yield _line(slot, row, None, asdict(replay.inputs), recorded_inputs_match(row, replay))


def retrospective_lines(
    plant: Plant, slots: Sequence[Slot], *, stored: bool, now: datetime
) -> Iterator[dict[str, object]]:
    if stored:
        yield from _stored_lines(plant, slots)
        return
    capacity = latest_capacity(plant.pk, as_of=now)
    if capacity is None:
        raise CommandError("The plant has no capacity list.", returncode=2)
    facts = latest_facts(plant, now)
    if facts is None:
        raise CommandError("The plant has no method facts.", returncode=2)
    for slot in slots:
        yield _trial_line(plant, facts, capacity, slot, now)


def _trial_line(
    plant: Plant, facts: PlantMethodFacts, capacity: PlantCapacity, slot: Slot, now: datetime
) -> dict[str, object]:
    started = time.monotonic()
    result = compute_retrospective(
        plant, facts, capacity, slot.slot_at, now, lambda: time.monotonic() - started
    )
    row = next(iter(result.rows), None)
    inputs = asdict(result.inputs) if result.inputs is not None else None
    return _line(slot, row, result.reason, inputs)
