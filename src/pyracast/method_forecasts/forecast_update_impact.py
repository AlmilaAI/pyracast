from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import IncidentEvidence, select_incidents
from pyracast.incidents.models import PARTIAL_EFFECTS, OutageEffect, PlantIncident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.models import Plant

from .forecast_update_scope import (
    PAST_TRAINING_TAIL_DAYS,
    call_fingerprint,
    call_key_for_issue,
    eligible_live_issues,
)

LARGE_UPDATE_CONFIRMATION_THRESHOLD = 31


@dataclass(frozen=True, slots=True)
class ForecastUpdateImpact:
    changed_days: int
    first_date: date | None
    last_date: date | None
    updating_days: int
    updating_first_date: date | None
    updating_last_date: date | None

    def confirmation_details(self) -> dict[str, object]:
        return {
            "changed_days": self.changed_days,
            "first_date": None if self.first_date is None else self.first_date.isoformat(),
            "last_date": None if self.last_date is None else self.last_date.isoformat(),
        }

    def impact_payload(self) -> dict[str, object] | None:
        if self.changed_days <= 0 or self.first_date is None or self.last_date is None:
            return None
        return {
            "changed_days": self.changed_days,
            "first_date": self.first_date,
            "last_date": self.last_date,
        }

    def receipt(self) -> dict[str, object] | None:
        if (
            self.updating_days <= 0
            or self.updating_first_date is None
            or self.updating_last_date is None
        ):
            return None
        return {
            "changed_days": self.updating_days,
            "first_date": self.updating_first_date,
            "last_date": self.updating_last_date,
        }


def _evidence_from_row(row: PlantIncident, now: datetime) -> IncidentEvidence:
    return IncidentEvidence(
        incident_id=row.pk or -1,
        revision_id=-1,
        revision=row.revision or 1,
        recorded_at=now,
        kind=row.kind,
        title=row.title,
        notes=row.notes,
        starts_at=row.starts_at,
        ends_at=row.ends_at,
        effect=OutageEffect(row.effect),
        stations_out=tuple(row.stations_out),
        available_dc_mw=row.available_dc_mw,
        declared_configuration_id=row.declared_configuration_id,
        cancelled_at=row.cancelled_at,
    )


def _merge_spans(
    spans: Sequence[tuple[datetime, datetime]],
) -> tuple[tuple[datetime, datetime], ...]:
    if not spans:
        return ()
    ordered = sorted(spans)
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _overlay_spans_on_day(
    incidents: Sequence[IncidentEvidence],
    day_start: datetime,
    day_end: datetime,
    *,
    unknown: bool,
) -> tuple[tuple[datetime, datetime], ...]:
    clipped: list[tuple[datetime, datetime]] = []
    for row in incidents:
        if unknown:
            if not row.effect_unknown:
                continue
        elif not row.stops_plant:
            continue
        start = max(row.starts_at.astimezone(UTC), day_start.astimezone(UTC))
        end = (
            day_end.astimezone(UTC)
            if row.ends_at is None
            else min(row.ends_at.astimezone(UTC), day_end.astimezone(UTC))
        )
        if end > start:
            clipped.append((start, end))
    return _merge_spans(clipped)


def _fact_on_day(facts: Sequence[Any], day: date) -> Any | None:
    chosen = None
    for entry in facts:
        if entry.first_day <= day:
            chosen = entry
        else:
            break
    return chosen


def _apply_hypothetical(
    before: Sequence[IncidentEvidence], proposed: PlantIncident, now: datetime
) -> tuple[IncidentEvidence, ...]:
    if proposed._state.adding:
        if proposed.cancelled_at is not None:
            return tuple(before)
        return (*before, _evidence_from_row(proposed, now))
    kept = [row for row in before if row.incident_id != proposed.pk]
    if proposed.cancelled_at is None:
        kept.append(_evidence_from_row(proposed, now))
    return tuple(kept)


def incident_forecast_impact(
    plant: Plant,
    before_incidents: Sequence[IncidentEvidence],
    after_incidents: Sequence[IncidentEvidence],
    now: datetime,
) -> ForecastUpdateImpact:
    if plant.current_configuration is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap = latest_capacity(plant.pk, as_of=now)
    if cap is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap_rows = capacity_rows(cap)
    zone = plant.region.timezone
    basis = plant.current_configuration.measurement_basis
    today = now.astimezone(ZoneInfo(zone)).date()

    issues = list(
        eligible_live_issues(plant)
        .select_related("facts")
        .order_by("target_date", "reference_at", "slot_at", "pk")
    )
    if not issues:
        return ForecastUpdateImpact(0, None, None, 0, None, None)

    before_facts = dated_facts_in_service(cap_rows, partial_outages(before_incidents), zone, basis)
    after_facts = dated_facts_in_service(cap_rows, partial_outages(after_incidents), zone, basis)

    distinct_days = sorted({row.target_date for row in issues})
    direct_changed: set[date] = set()
    for day in distinct_days:
        day_start, day_end = local_day_bounds(day, zone)
        if (
            _fact_on_day(before_facts, day) != _fact_on_day(after_facts, day)
            or _overlay_spans_on_day(before_incidents, day_start, day_end, unknown=False)
            != _overlay_spans_on_day(after_incidents, day_start, day_end, unknown=False)
            or _overlay_spans_on_day(before_incidents, day_start, day_end, unknown=True)
            != _overlay_spans_on_day(after_incidents, day_start, day_end, unknown=True)
        ):
            direct_changed.add(day)

    # Identify changed training spans for partial and meter-excluding incidents.
    before_map = {row.incident_id: row for row in before_incidents}
    after_map = {row.incident_id: row for row in after_incidents}
    changed_spans: list[tuple[date, date]] = []
    tz = ZoneInfo(zone)
    max_day = max(distinct_days)
    for inc_id in set(before_map) | set(after_map):
        old = before_map.get(inc_id)
        new = after_map.get(inc_id)
        if (
            old is not None
            and new is not None
            and (
                old.starts_at == new.starts_at
                and old.ends_at == new.ends_at
                and old.effect == new.effect
                and old.stations_out == new.stations_out
                and old.available_dc_mw == new.available_dc_mw
            )
        ):
            continue
        for item in (old, new):
            if item is not None and (item.effect in PARTIAL_EFFECTS or excludes_meter_hours(item)):
                s_day = item.starts_at.astimezone(tz).date()
                e_day = (
                    max_day
                    if item.ends_at is None
                    else (item.ends_at - timedelta(microseconds=1)).astimezone(tz).date()
                )
                if e_day >= s_day:
                    changed_spans.append((s_day, e_day))

    # Determine which live forecast days require a replay update (version write).
    updating: set[date] = set()
    grouped: dict[tuple[datetime, datetime, str], list[Any]] = {}
    for row in issues:
        key = call_key_for_issue(row, zone)
        grouped.setdefault((key.reference_at, key.slot_at, key.call_scope), []).append(row)

    for (ref_at, _slot_at, _scope), call_issues in grouped.items():
        rep = call_issues[0]
        call_days = tuple(sorted({r.target_date for r in call_issues}))
        key = call_key_for_issue(rep, zone)
        max_meter_end, _ = local_day_bounds(min(call_days), zone)
        raw_known = rep.inputs.get("meter_known_by")
        cutoff = datetime.fromisoformat(raw_known) if isinstance(raw_known, str) else ref_at
        effective_meter_end = min(max_meter_end, cutoff)
        fp_before = call_fingerprint(
            key,
            call_days,
            capacity_rows_list=cap_rows,
            history_from=rep.facts.history_from,
            incidents=before_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
        )
        fp_after = call_fingerprint(
            key,
            call_days,
            capacity_rows_list=cap_rows,
            history_from=rep.facts.history_from,
            incidents=after_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
        )
        if fp_before == fp_after:
            continue
        is_forward = max(call_days) >= today
        if is_forward:
            updating.update(call_days)
            continue
        call_direct = any(day in direct_changed for day in call_days)
        call_tail = any(
            s_day < day <= e_day + timedelta(days=PAST_TRAINING_TAIL_DAYS)
            for day in call_days
            for s_day, e_day in changed_spans
        )
        if call_direct or call_tail:
            updating.update(call_days)

    return ForecastUpdateImpact(
        changed_days=len(direct_changed),
        first_date=min(direct_changed) if direct_changed else None,
        last_date=max(direct_changed) if direct_changed else None,
        updating_days=len(updating),
        updating_first_date=min(updating) if updating else None,
        updating_last_date=max(updating) if updating else None,
    )


def incident_impact_for_write(
    plant: Plant,
    proposed: PlantIncident,
    now: datetime,
) -> ForecastUpdateImpact:
    if plant.current_configuration is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap = latest_capacity(plant.pk, as_of=now)
    if cap is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    start_at = datetime(2000, 1, 1, tzinfo=UTC)
    end_at = now + timedelta(days=14)
    before = select_incidents(plant.pk, start_at, end_at, now)
    after = _apply_hypothetical(before, proposed, now)
    return incident_forecast_impact(plant, before, after, now)
