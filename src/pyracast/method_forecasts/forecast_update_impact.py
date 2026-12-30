from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models.fields.json import KeyTextTransform, KeyTransform

from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import CapacityInService, capacity_timeline
from pyracast.incidents.evidence import IncidentEvidence, select_incidents
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, latest_capacity
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import Plant, plant_is_update_eligible
from pyracast.regions.delivery import last_shown_day
from pyracast.solar import daylight_window

from .forecast_update_scope import (
    PAST_TRAINING_TAIL_DAYS,
    call_facts,
    call_fingerprint,
    call_key_for_issue,
    clipped_meter_exclusions,
    effective_changed_spans,
    effective_layouts_series,
    eligible_live_issues,
    merge_time_spans,
    recorded_meter_window_end,
    value_on_day,
)

LARGE_UPDATE_CONFIRMATION_THRESHOLD = 31
IMPACT_START = datetime(2000, 1, 1, tzinfo=UTC)
IMPACT_HORIZON = timedelta(days=14)


class TomorrowForecast(models.TextChoices):
    """What a full stop that is going on makes of tomorrow's forecast."""

    ZERO = "zero", "Zero"
    UNAFFECTED = "unaffected", "Unaffected"


@dataclass(frozen=True, slots=True)
class ChangeAhead:
    """What records change in the daylight still to come today and tomorrow."""

    # The first and last moments with another figure; none where only an outage of unknown effect
    # changes, which is named beside the forecast and leaves its figures.
    figures: tuple[datetime, datetime] | None


@dataclass(frozen=True, slots=True)
class ForecastUpdateImpact:
    changed_days: int
    first_date: date | None
    last_date: date | None
    updating_days: int
    updating_first_date: date | None
    updating_last_date: date | None
    ahead: ChangeAhead | None = None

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

    def updates(self, day: date) -> bool:
        first, last = self.updating_first_date, self.updating_last_date
        return first is not None and last is not None and first <= day <= last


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
        grid_limit_mw=row.grid_limit_mw,
        declared_configuration_id=row.declared_configuration_id,
        cancelled_at=row.cancelled_at,
        planned=row.planned,
        called=row.automatic,
    )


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
    return merge_time_spans(clipped)


def _stops_differ(
    before: Sequence[IncidentEvidence],
    after: Sequence[IncidentEvidence],
    start: datetime,
    end: datetime,
) -> bool:
    return any(
        _overlay_spans_on_day(before, start, end, unknown=unknown)
        != _overlay_spans_on_day(after, start, end, unknown=unknown)
        for unknown in (False, True)
    )


def _difference(
    before: Sequence[tuple[datetime, datetime]], after: Sequence[tuple[datetime, datetime]]
) -> tuple[datetime, datetime] | None:
    def covers(spans: Sequence[tuple[datetime, datetime]], moment: datetime) -> bool:
        return any(start <= moment < end for start, end in spans)

    edges = sorted({edge for span in (*before, *after) for edge in span})
    changed = [
        (start, end)
        for start, end in pairwise(edges)
        if covers(before, start) != covers(after, start)
    ]
    return (changed[0][0], changed[-1][1]) if changed else None


def _partial_change_span(
    before_rows: Sequence[Row],
    after_rows: Sequence[Row],
    before: Sequence[IncidentEvidence],
    after: Sequence[IncidentEvidence],
    zone: str,
    basis: str,
    start: datetime,
    end: datetime,
) -> tuple[datetime, datetime] | None:
    def state(capacity: CapacityInService) -> tuple[float, float, object]:
        cap_mw = method_cap_mw(capacity.row, basis)
        return capacity.row.dc_capacity_mw, cap_mw, capacity.part_in_service(cap_mw)

    try:
        before_tl = capacity_timeline(before_rows, partial_outages(for_meter(before, basis)), zone)
        after_tl = capacity_timeline(after_rows, partial_outages(for_meter(after, basis)), zone)
        before_slices = before_tl.slices(start, end)
        after_slices = after_tl.slices(start, end)
    except ValueError:
        return start, end
    edges = sorted({edge for s, e, _ in (*before_slices, *after_slices) for edge in (s, e)})
    changed = [
        (left, right)
        for left, right in pairwise(edges)
        if state(before_tl.at(left).capacity) != state(after_tl.at(left).capacity)
    ]
    return (changed[0][0], changed[-1][1]) if changed else None


def _change_ahead(
    before: Sequence[IncidentEvidence],
    after: Sequence[IncidentEvidence],
    light: Sequence[tuple[datetime, datetime]],
    now: datetime,
    *,
    partial_span: tuple[datetime, datetime] | None,
) -> ChangeAhead | None:
    if not light or light[-1][1] <= now:
        return None
    start, end = max(light[0][0], now), light[-1][1]
    stop_span = _difference(
        _overlay_spans_on_day(before, start, end, unknown=False),
        _overlay_spans_on_day(after, start, end, unknown=False),
    )
    spans = [span for span in (partial_span, stop_span) if span is not None]
    if spans:
        return ChangeAhead((min(s for s, _ in spans), max(e for _, e in spans)))
    if _stops_differ(before, after, start, end):
        return ChangeAhead(None)
    return None


def _apply_hypothetical(
    before: Sequence[IncidentEvidence], proposed: PlantIncident, now: datetime
) -> tuple[IncidentEvidence, ...]:
    if proposed._state.adding:
        return (*before, _evidence_from_row(proposed, now))
    kept = [row for row in before if row.incident_id != proposed.pk]
    if proposed.cancelled_at is None:
        kept.append(_evidence_from_row(proposed, now))
    return tuple(kept)


def incident_forecast_impact(  # noqa: C901
    plant: Plant,
    before_incidents: Sequence[IncidentEvidence],
    after_incidents: Sequence[IncidentEvidence],
    now: datetime,
    *,
    before_capacity: Sequence[Row] | None = None,
) -> ForecastUpdateImpact:
    if not plant_is_update_eligible(plant) or (config := plant.current_configuration) is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap = latest_capacity(plant.pk, as_of=now)
    if cap is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap_rows = capacity_rows(cap)
    before_rows = tuple(before_capacity) if before_capacity is not None else cap_rows
    zone = plant.region.timezone
    basis = config.measurement_basis
    before_incidents = for_meter(before_incidents, basis)
    after_incidents = for_meter(after_incidents, basis)
    today = now.astimezone(ZoneInfo(zone)).date()

    issues = list(
        eligible_live_issues(plant, today=today)
        .select_related("facts")
        .annotate(
            meter_known_by_raw=KeyTextTransform("meter_known_by", "inputs"),
            read_through_raw=KeyTextTransform(
                "read_through", KeyTransform("calculation", "inputs")
            ),
        )
        .only(
            "id",
            "plant_id",
            "target_date",
            "reference_at",
            "slot_at",
            "facts__history_from",
        )
        .order_by("target_date", "reference_at", "slot_at", "pk")
    )
    if not issues:
        return ForecastUpdateImpact(0, None, None, 0, None, None)

    layouts = effective_layouts_series(cap_rows)
    before_layouts = layouts if before_rows is cap_rows else effective_layouts_series(before_rows)
    distinct_days = sorted({row.target_date for row in issues})
    direct_changed: set[date] = set()
    ahead: ChangeAhead | None = None
    for day in distinct_days:
        day_start, day_end = local_day_bounds(day, zone)
        try:
            before_facts = call_facts(before_rows, before_incidents, zone, basis, day, day)
            after_facts = call_facts(cap_rows, after_incidents, zone, basis, day, day)
            in_service_differs = value_on_day(before_facts, day) != value_on_day(after_facts, day)
        except ValueError:
            in_service_differs = True
        if in_service_differs or _stops_differ(
            before_incidents, after_incidents, day_start, day_end
        ):
            direct_changed.add(day)
        if day in (today, today + timedelta(days=1)):
            light = daylight_window(day, zone, config.latitude, config.longitude).windows
            partial_span = (
                _partial_change_span(
                    before_rows,
                    cap_rows,
                    before_incidents,
                    after_incidents,
                    zone,
                    basis,
                    max(light[0][0], now),
                    light[-1][1],
                )
                if in_service_differs and light and light[-1][1] > now
                else None
            )
            change = _change_ahead(
                before_incidents,
                after_incidents,
                light,
                now,
                partial_span=partial_span,
            )
            if ahead is None or ahead.figures is None:
                ahead = change or ahead
            elif change is not None and change.figures is not None:
                ahead = ChangeAhead((ahead.figures[0], change.figures[1]))

    # Determine which live forecast days require a replay update (version write).
    updating: set[date] = set()
    grouped: dict[tuple[datetime, datetime, str], list[Any]] = {}
    for row in issues:
        key = call_key_for_issue(row, zone)
        grouped.setdefault((key.reference_at, key.slot_at, key.call_scope), []).append(row)

    for call_issues in grouped.values():
        rep = call_issues[0]
        call_days = tuple(sorted({r.target_date for r in call_issues}))
        key = call_key_for_issue(rep, zone)
        inputs_map: dict[str, object] = {
            "meter_known_by": rep.meter_known_by_raw,
            "calculation": {"read_through": rep.read_through_raw},
        }
        # A forecast read no reading of the hours after its reference time.
        effective_meter_end = min(
            rep.reference_at,
            recorded_meter_window_end(rep.reference_at, inputs_map, call_days, zone),
        )
        try:
            before_facts = call_facts(
                before_rows,
                before_incidents,
                zone,
                basis,
                rep.facts.history_from,
                max(call_days),
            )
            after_facts = call_facts(
                cap_rows,
                after_incidents,
                zone,
                basis,
                rep.facts.history_from,
                max(call_days),
            )
        except ValueError:
            continue
        fp_before = call_fingerprint(
            key,
            call_days,
            capacity_rows_list=before_rows,
            history_from=rep.facts.history_from,
            incidents=before_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
            layouts=before_layouts,
            facts=before_facts,
        )
        fp_after = call_fingerprint(
            key,
            call_days,
            capacity_rows_list=cap_rows,
            history_from=rep.facts.history_from,
            incidents=after_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
            layouts=layouts,
            facts=after_facts,
        )
        if fp_before == fp_after:
            continue
        is_forward = max(call_days) >= today
        if is_forward:
            updating.update(call_days)
            continue
        call_first = max(rep.facts.history_from, cap_rows[0].first_day)
        call_history_start, _ = local_day_bounds(call_first, zone)
        before_excl = clipped_meter_exclusions(
            before_incidents, call_history_start, effective_meter_end
        )
        after_excl = clipped_meter_exclusions(
            after_incidents, call_history_start, effective_meter_end
        )
        _, fact_spans, excl_spans = effective_changed_spans(
            before_layouts=before_layouts,
            after_layouts=layouts,
            before_facts=before_facts,
            after_facts=after_facts,
            before_exclusions=before_excl,
            after_exclusions=after_excl,
            first_day=call_first,
            last_day=max(call_days),
            zone=zone,
        )
        changed_spans = [*fact_spans, *excl_spans]
        call_direct = any(day in direct_changed for day in call_days)
        call_tail = any(
            s_day < day <= e_day + timedelta(days=PAST_TRAINING_TAIL_DAYS)
            for day in call_days
            for s_day, e_day in changed_spans
        )
        if call_direct or call_tail:
            updating.update(call_days)

    if (shown_through := last_shown_day(plant.region, now)) is not None:
        direct_changed = {day for day in direct_changed if day <= shown_through}
        updating = {day for day in updating if day <= shown_through}
    return ForecastUpdateImpact(
        changed_days=len(direct_changed),
        first_date=min(direct_changed) if direct_changed else None,
        last_date=max(direct_changed) if direct_changed else None,
        updating_days=len(updating),
        updating_first_date=min(updating) if updating else None,
        updating_last_date=max(updating) if updating else None,
        ahead=ahead,
    )


def incident_impact_for_write(
    plant: Plant,
    proposed: PlantIncident,
    now: datetime,
    *,
    before_capacity: Sequence[Row] | None = None,
) -> ForecastUpdateImpact:
    return incidents_impact_for_write(plant, (proposed,), now, before_capacity=before_capacity)


def incidents_impact_for_write(
    plant: Plant,
    proposed: Sequence[PlantIncident],
    now: datetime,
    *,
    before_capacity: Sequence[Row] | None = None,
) -> ForecastUpdateImpact:
    if not plant_is_update_eligible(plant):
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    cap = latest_capacity(plant.pk, as_of=now)
    if cap is None:
        return ForecastUpdateImpact(0, None, None, 0, None, None)
    before = select_incidents(plant.pk, IMPACT_START, now + IMPACT_HORIZON, now)
    after = before
    for row in proposed:
        after = _apply_hypothetical(after, row, now)
    return incident_forecast_impact(plant, before, after, now, before_capacity=before_capacity)


def created_incidents_impact(
    plant: Plant,
    created: Sequence[PlantIncident],
    now: datetime,
    *,
    before_capacity: Sequence[Row] | None = None,
) -> ForecastUpdateImpact:
    """What records just written together change, against the plant without any of them."""
    ids = {row.pk for row in created}
    recorded = select_incidents(plant.pk, IMPACT_START, now + IMPACT_HORIZON, now)
    before = [row for row in recorded if row.incident_id not in ids]
    after = [
        *before,
        *(_evidence_from_row(row, now) for row in created if row.cancelled_at is None),
    ]
    return incident_forecast_impact(plant, before, after, now, before_capacity=before_capacity)


def tomorrow_forecast(
    plant: Plant, row: PlantIncident, impacts: Sequence[ForecastUpdateImpact], now: datetime
) -> TomorrowForecast | None:
    """None without a forecast of tomorrow, for a stop that ends only in the course of it, and
    where an ended stop still has tomorrow calculated anew without its hours."""
    if row.cancelled_at is not None or row.effect != OutageEffect.PLANT_STOPPED:
        return None
    zone = plant.region.timezone
    today = now.astimezone(ZoneInfo(zone)).date()
    tomorrow = today + timedelta(days=1)
    begins, ends = local_day_bounds(tomorrow, zone)
    stands_through = row.ends_at is None or row.ends_at >= ends
    if row.starts_at > now or not (
        stands_through or (row.ends_at is not None and now < row.ends_at <= begins)
    ):
        return None
    if not eligible_live_issues(plant, today=today).filter(target_date=tomorrow).exists():
        return None
    if stands_through:
        return TomorrowForecast.ZERO
    if any(impact.updates(tomorrow) for impact in impacts):
        return None
    return TomorrowForecast.UNAFFECTED
