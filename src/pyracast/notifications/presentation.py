from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from math import fsum
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from pyracast.incidents.evidence import decode_moment
from pyracast.incidents.models import OutageEffect
from pyracast.incidents.open_losses import (
    ContradictionEvidence,
    OpenLossPrompt,
    OpenLossQuestionKind,
    StopQuestionKind,
    decode_optional_day,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assumed_state import AssumedState
from pyracast.method_forecasts.other_figure import (
    Assumption,
    OpenOutageItem,
    ReturnHourStates,
)
from pyracast.notifications.event_messages import Step
from pyracast.outreach.last_mail import LastMailState
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.incident_forecasts import UNKNOWN_IMPACT_FLAG
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, FORECAST_INTERVAL_MINUTES
from pyracast.plants.offer import HourlyOffer
from pyracast.plants.report_identity import MailIdentity

# In the context of an email whose outages could not be read when it was written.
OUTAGES_UNCHECKED_SINCE = "outages_unchecked_since"


@dataclass(frozen=True)
class ReportInterval:
    start: datetime
    end: datetime
    energy: float | None
    outage_energy: float | None
    complete: bool
    outage_complete: bool


@dataclass(frozen=True)
class OtherDay:
    """The same day under another assumption about its outage, read like the day itself."""

    assumption: Assumption
    day: ReportDay

    @cached_property
    def _energies(self) -> dict[tuple[datetime, datetime], float | None]:
        rows = (*self.day.intervals, *self.day.quarter_intervals)
        return {(row.start, row.end): row.energy if row.complete else None for row in rows}

    def energy(self, item: ReportInterval) -> float | None:
        return self._energies.get((item.start, item.end))


@dataclass(frozen=True)
class ReportDay:
    day: date
    slot_at: datetime | None
    total: float | None
    partial: float
    coverage: float | None
    outage_total: float | None
    outage_partial: float
    outage_coverage: float | None
    has_outage: bool
    intervals: tuple[ReportInterval, ...]
    quarter_intervals: tuple[ReportInterval, ...] = ()
    outage_status: str | None = None
    offer: HourlyOffer | None = None
    price_stop: bool = False
    outage_unknown: bool = False
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES
    update_status: str = ""
    outage_pending: bool = False
    update_as_of: datetime | None = None
    daylight: tuple[tuple[datetime, datetime], ...] = ()
    limit_mw: float | None = None
    other: OtherDay | None = None
    grid_limits: tuple[tuple[datetime, datetime | None, float], ...] = ()
    return_hours: ReturnHourStates | None = None

    @property
    def listed_quarters(self) -> tuple[ReportInterval, ...]:
        return tuple(
            item
            for item in self.quarter_intervals
            if _overlaps_daylight(item.start, item.end, self.daylight)
        )


@dataclass(frozen=True)
class LastMailNote:
    text: str
    is_warning: bool


@dataclass(frozen=True)
class ForecastReport(MailIdentity):
    timezone: str
    prepared_at: datetime
    days: tuple[ReportDay, ...]
    display_units: DisplayUnits
    stale: bool
    provisional_record_days: int | None = None
    latest_usable_production_day: date | None = None
    old_production_day: date | None = None
    assumed_state: AssumedState | None = None
    plant_back_at: datetime | None = None
    update_lead: str = ""
    update_details: tuple[str, ...] = ()
    only_today_changed: bool = False
    previous_total: float | None = None
    later_mail_by: datetime | None = None
    open_losses: tuple[OpenLossPrompt, ...] = ()
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES
    today_provisional: bool = False
    outages_unchecked_since: datetime | None = None
    missing_forecast: Step | None = None
    in_preparation: bool = False
    details_to_check: Step | None = None
    last_mail: LastMailNote | None = None

    @property
    def mailed_days(self) -> tuple[ReportDay, ...]:
        """An email carries no provisional forecast and no today with unchecked outages, and must
        not say that today has none."""
        left_out = self.today_provisional or self.outages_unchecked_since is not None
        return self.days[1:] if left_out else self.days

    @property
    def state_in_service(self) -> AssumedState | None:
        """None for the whole plant, and on a day a full outage leaves no hour of."""
        state = self.tomorrow_assumed_state
        if state is None or state.whole_plant:
            return None
        return state

    @property
    def tomorrow_assumed_state(self) -> AssumedState | None:
        """Tomorrow's counted plant state while tomorrow has a running forecast."""
        if self.assumed_state is None or not self._runs_tomorrow:
            return None
        return self.assumed_state

    @property
    def stations_back(self) -> int:
        """Stations still out today that tomorrow's forecast counts on."""
        state = self.assumed_state
        return state.stations_back if state is not None and self._runs_tomorrow else 0

    @property
    def plant_runs_again_at(self) -> datetime | None:
        """When the full stop of this moment ends, if tomorrow's forecast counts on it."""
        return self.plant_back_at if self._runs_tomorrow else None

    @property
    def _runs_tomorrow(self) -> bool:
        shown = figure(self.days[-1])
        return shown.gap != "missing" and not shown.stands_still

    @property
    def unit(self) -> str:
        return self.display_units.energy


@dataclass(frozen=True)
class Figure:
    value: float | None
    gap: Literal["", "incomplete", "missing"]
    outage: Literal["", "included", "excluded", "unknown"]
    outage_planned: bool = False
    price_stop: bool = False
    outage_unknown: bool = False

    @property
    def stands_still(self) -> bool:
        return self.outage == "included" and self.value == 0


def figure(day: ReportDay) -> Figure:
    if day.total is None:
        return Figure(None, "incomplete" if day.coverage or day.outage_pending else "missing", "")
    if not day.has_outage:
        return Figure(day.total, "", "")
    if day.outage_status == "unknown_impact":
        return Figure(day.total, "", "unknown", outage_unknown=True)
    if day.outage_total is None:
        return Figure(day.total, "", "excluded", outage_unknown=day.outage_unknown)
    return Figure(
        day.outage_total,
        "",
        "included",
        outage_planned=day.outage_status == "planned",
        price_stop=day.price_stop,
        outage_unknown=day.outage_unknown,
    )


def interval_value(item: ReportInterval, shown: Figure) -> float | None:
    if shown.outage == "included":
        return item.outage_energy if item.outage_complete else None
    return item.energy if item.complete else None


def listed_intervals(
    items: tuple[ReportInterval, ...], units: DisplayUnits, other: OtherDay | None
) -> tuple[ReportInterval, ...]:
    """Without the first and last hours or quarters whose forecast reads 0, here and in the other
    figure. One that a stop brings to zero stays, as does one without a forecast."""
    shown = [
        position
        for position, item in enumerate(items)
        if not item.complete
        or units.round_hourly(item.energy) != 0
        or (other and units.round_hourly(other.energy(item)))
    ]
    return items[shown[0] : shown[-1] + 1] if shown else items


def report_summary(payload: dict[str, object] | None) -> dict[str, object]:
    if payload is None:
        return {}
    return cast(dict[str, object], payload["daylight"])


def _energy(row: dict[str, object]) -> float | None:
    value = row.get("energy_mwh")
    if value is not None:
        return float(cast(float, value))
    if cast(float, row.get("coverage_fraction") or 0) > 0:
        return float(cast(float, row.get("partial_energy_mwh", 0)))
    return None


def _rows(payload: dict[str, object] | None) -> list[dict[str, object]]:
    if payload is None:
        return []
    return cast(list[dict[str, object]], payload["intervals"])


def _daylight_windows(payload: dict[str, object]) -> tuple[tuple[datetime, datetime], ...]:
    daylight = cast(dict[str, object], payload["daylight"])
    return tuple(
        (datetime.fromisoformat(window["start"]), datetime.fromisoformat(window["end"]))
        for window in cast(list[dict[str, str]], daylight["windows"])
    )


def _overlaps_daylight(
    begin: datetime, end: datetime, windows: Sequence[tuple[datetime, datetime]]
) -> bool:
    return any(begin < window_end and end > window_start for window_start, window_end in windows)


def _visible(row: dict[str, object], payload: dict[str, object]) -> bool:
    begin = datetime.fromisoformat(cast(str, row["start"]))
    end = datetime.fromisoformat(cast(str, row["end"]))
    return _overlaps_daylight(begin, end, _daylight_windows(payload))


def _tiles_hour(quarters: Sequence[ReportInterval], hour_start: datetime) -> bool:
    if len(quarters) != 4:
        return False
    return all(
        item.start == hour_start + timedelta(minutes=15 * index)
        and item.end == hour_start + timedelta(minutes=15 * (index + 1))
        for index, item in enumerate(quarters)
    )


def _group_quarter_hours(
    normal: dict[str, object],
    outage: dict[str, object] | None,
    *,
    day: date,
    timezone: str,
) -> tuple[tuple[ReportInterval, ...], tuple[ReportInterval, ...]]:
    raw_start = normal.get("start")
    day_start = (
        datetime.fromisoformat(raw_start).astimezone(UTC)
        if isinstance(raw_start, str)
        else local_day_bounds(day, timezone)[0].astimezone(UTC)
    )
    outage_rows = {
        (
            datetime.fromisoformat(cast(str, row["start"])).astimezone(UTC),
            datetime.fromisoformat(cast(str, row["end"])).astimezone(UTC),
        ): row
        for row in _rows(outage)
    }
    buckets: dict[int, list[ReportInterval]] = {}
    for row in _rows(normal):
        begin = datetime.fromisoformat(cast(str, row["start"])).astimezone(UTC)
        end = datetime.fromisoformat(cast(str, row["end"])).astimezone(UTC)
        other = outage_rows.get((begin, end), {})
        hour_index = int((begin - day_start).total_seconds() // 3600)
        buckets.setdefault(hour_index, []).append(
            ReportInterval(
                start=begin,
                end=end,
                energy=_energy(row),
                outage_energy=_energy(other),
                complete=row.get("complete") is True,
                outage_complete=other.get("complete") is True,
            )
        )
    windows = _daylight_windows(normal)
    hourly_rows: list[ReportInterval] = []
    quarter_rows: list[ReportInterval] = []
    for hour_index in sorted(buckets):
        hour_start = day_start + timedelta(hours=hour_index)
        hour_end = hour_start + timedelta(hours=1)
        if not _overlaps_daylight(hour_start, hour_end, windows):
            continue
        quarters = sorted(buckets[hour_index], key=lambda item: (item.start, item.end))
        tiled = _tiles_hour(quarters, hour_start)
        normal_complete = tiled and all(
            item.complete and item.energy is not None for item in quarters
        )
        outage_complete = tiled and all(
            item.outage_complete and item.outage_energy is not None for item in quarters
        )
        hourly_rows.append(
            ReportInterval(
                start=hour_start,
                end=hour_end,
                energy=fsum(cast(float, item.energy) for item in quarters)
                if normal_complete
                else None,
                outage_energy=fsum(cast(float, item.outage_energy) for item in quarters)
                if outage_complete
                else None,
                complete=normal_complete,
                outage_complete=outage_complete,
            )
        )
        quarter_rows.extend(quarters)
    return tuple(hourly_rows), tuple(quarter_rows)


def _intervals(
    normal: dict[str, object] | None, outage: dict[str, object] | None
) -> tuple[ReportInterval, ...]:
    if normal is None:
        return ()
    outage_rows = {cast(str, row["start"]): row for row in _rows(outage)}
    rows = []
    for row in _rows(normal):
        begin = datetime.fromisoformat(cast(str, row["start"]))
        end = datetime.fromisoformat(cast(str, row["end"]))
        if not _visible(row, normal):
            continue
        other = outage_rows.get(cast(str, row["start"]), {})
        rows.append(
            ReportInterval(
                start=begin,
                end=end,
                energy=_energy(row),
                outage_energy=_energy(other),
                complete=row.get("complete") is True,
                outage_complete=other.get("complete") is True,
            )
        )
    return tuple(rows)


def _day_interval(normal: dict[str, object] | None, fallback: int) -> int:
    if normal is not None:
        raw = normal.get("resolution_minutes")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw in FORECAST_INTERVAL_MINUTES:
            return raw
    return fallback


def hourly_decimal_values(
    day: ReportDay, shown: Figure
) -> dict[tuple[datetime, datetime], Decimal]:
    values = {}
    for hour in day.intervals:
        start, end = hour.start.astimezone(UTC), hour.end.astimezone(UTC)
        value = interval_value(hour, shown)
        if value is None or end - start != timedelta(hours=1):
            continue
        if day.resolution_minutes == 15:
            quarters = [q for q in day.quarter_intervals if start <= q.start < end]
            if not _tiles_hour(quarters, start):
                continue
            amount = sum((Decimal(repr(interval_value(q, shown))) for q in quarters), Decimal(0))
        else:
            amount = Decimal(repr(value))
        values[start, end] = amount
    return values


def day_from_payloads(
    day: date,
    normal: dict[str, object] | None,
    outage: dict[str, object] | None,
    *,
    outage_status: str | None,
    report_interval: int,
    timezone: str,
) -> ReportDay:
    summary, alternative = report_summary(normal), report_summary(outage)
    day_interval = _day_interval(normal, report_interval)
    if normal is not None and normal.get("resolution_minutes") == 15:
        intervals, quarter_intervals = _group_quarter_hours(
            normal, outage, day=day, timezone=timezone
        )
    else:
        intervals, quarter_intervals = _intervals(normal, outage), ()
    raw_limit = normal.get("limit_mw") if normal is not None else None
    limit_mw = (
        float(raw_limit)
        if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) and raw_limit > 0
        else None
    )
    return ReportDay(
        day=day,
        slot_at=None,
        total=cast(float | None, summary.get("energy_mwh")),
        partial=cast(float, summary.get("partial_energy_mwh", 0)),
        coverage=cast(float | None, summary.get("coverage_fraction")),
        outage_total=cast(float | None, alternative.get("energy_mwh")),
        outage_partial=cast(float, alternative.get("partial_energy_mwh", 0)),
        outage_coverage=cast(float | None, alternative.get("coverage_fraction")),
        has_outage=outage is not None,
        outage_pending="outage_update_pending"
        in cast(list[str], (normal or {}).get("quality_flags", ())),
        intervals=intervals,
        quarter_intervals=quarter_intervals,
        outage_status=outage_status,
        outage_unknown=UNKNOWN_IMPACT_FLAG
        in cast(list[str], (outage or {}).get("quality_flags", ())),
        resolution_minutes=day_interval,
        daylight=_daylight_windows(normal) if normal is not None else (),
        limit_mw=limit_mw,
    )


def _return_hour_states(raw: object) -> ReturnHourStates | None:
    if not isinstance(raw, Mapping):
        return None
    raw_outages = raw.get("outages")
    raw_hourly = raw.get("hourly_states")
    if not isinstance(raw_outages, list) or not isinstance(raw_hourly, list) or not raw_outages:
        return None
    outages = tuple(
        OpenOutageItem(
            effect=str(item["effect"]),
            stations_out=tuple(int(s) for s in item.get("stations_out") or ()),
            grid_limit_mw=item.get("grid_limit_mw"),
            available_dc_mw=(
                None if item.get("available_dc_mw") is None else float(item["available_dc_mw"])
            ),
        )
        for item in raw_outages
    )
    hourly_states = tuple(
        {str(key): float(value) for key, value in state.items()} for state in raw_hourly
    )
    raw_quarters = raw.get("quarter_states")
    quarter_states = (
        tuple({str(key): float(value) for key, value in state.items()} for state in raw_quarters)
        if isinstance(raw_quarters, list)
        else ()
    )
    raw_hours = raw.get("hours")
    hours = tuple(str(hour) for hour in raw_hours) if isinstance(raw_hours, list) else ()
    return ReturnHourStates(
        outages=outages,
        hourly_states=hourly_states,
        quarter_states=quarter_states,
        hours=hours,
    )


def _day(
    day: date,
    normal: dict[str, object] | None,
    outage: dict[str, object] | None,
    *,
    slot_at: str | None,
    outage_status: str | None,
    report_interval: int,
    timezone: str,
    update_status: str = "",
    update_as_of: str | None = None,
    other: Mapping[str, Any] | None = None,
    grid_limits: Sequence[Mapping[str, Any]] = (),
    return_hours: Mapping[str, Any] | None = None,
    offer: HourlyOffer | None = None,
    price_stop: bool = False,
) -> ReportDay:
    return replace(
        day_from_payloads(
            day,
            normal,
            outage,
            outage_status=outage_status,
            report_interval=report_interval,
            timezone=timezone,
        ),
        other=OtherDay(
            Assumption(other["assumption"]),
            day_from_payloads(
                day,
                other["result"],
                None,
                outage_status=None,
                report_interval=report_interval,
                timezone=timezone,
            ),
        )
        if other
        else None,
        grid_limits=tuple(
            (
                datetime.fromisoformat(item["starts_at"]).astimezone(ZoneInfo(timezone)),
                datetime.fromisoformat(item["ends_at"]).astimezone(ZoneInfo(timezone))
                if item["ends_at"]
                else None,
                float(item["grid_limit_mw"]),
            )
            for item in grid_limits
        ),
        return_hours=_return_hour_states(return_hours),
        price_stop=price_stop,
        offer=offer,
        slot_at=datetime.fromisoformat(slot_at) if slot_at else None,
        update_status=update_status,
        update_as_of=datetime.fromisoformat(update_as_of) if update_as_of else None,
    )


def _contradiction(raw: object) -> ContradictionEvidence | None:
    if raw is None:
        return None
    evidence = cast(Mapping[str, Any], raw)
    return ContradictionEvidence(
        starts_at=datetime.fromisoformat(evidence["starts_at"]),
        ends_at=datetime.fromisoformat(evidence["ends_at"]),
        peak_mw=evidence["peak_mw"],
        remaining_cap_mw=evidence["remaining_cap_mw"],
        recorded_stations_out_count=evidence["recorded_stations_out_count"],
    )


def _open_loss_prompt(row: Mapping[str, Any]) -> OpenLossPrompt:
    panels = row["panels_mwp"]
    question = cast(str, row["question"])
    questions = StopQuestionKind if question in StopQuestionKind else OpenLossQuestionKind
    raw_stations = row.get("stations_out")
    stations_out: tuple[int, ...] = ()
    if raw_stations is not None:
        if not isinstance(raw_stations, list) or any(
            isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in raw_stations
        ):
            raise ValueError("Invalid stations_out in open-loss prompt.")
        stations_out = tuple(raw_stations)
    return OpenLossPrompt(
        effect=OutageEffect(cast(str, row["effect"])),
        since=date.fromisoformat(cast(str, row["since"])),
        since_clock=cast(str | None, row.get("since_clock")),
        question=questions(question),
        grid_limit_mw=row.get("grid_limit_mw"),
        panels_mwp=None if panels is None else float(panels),
        stations_out_count=cast(int | None, row["stations_out_count"]),
        stations_out=stations_out,
        stated_end=decode_moment(row.get("stated_end")),
        contradiction=_contradiction(row.get("contradiction")),
    )


def open_loss_prompts(rows: Sequence[Mapping[str, Any]]) -> tuple[OpenLossPrompt, ...]:
    return tuple(_open_loss_prompt(row) for row in rows)


def tomorrow_assumed_state(context: Mapping[str, Any]) -> AssumedState | None:
    """Tomorrow's counted plant state when tomorrow has a running forecast."""
    raw = context.get("assumed_state")
    if not isinstance(raw, Mapping):
        return None
    shown = figure(report_days(context)[-1])
    if shown.gap == "missing" or shown.stands_still:
        return None
    return AssumedState.from_dict(raw)


def report_days(context: Mapping[str, Any]) -> tuple[ReportDay, ...]:
    return tuple(
        _day(
            date.fromisoformat(row["date"]),
            row["normal"],
            row["outage"],
            slot_at=row["slot_at"],
            outage_status=row.get("outage_status"),
            report_interval=context.get("resolution_minutes", DEFAULT_FORECAST_INTERVAL_MINUTES),
            timezone=context["timezone"],
            update_status=row.get("update_status") or "",
            update_as_of=row.get("update_as_of"),
            other=row.get("other"),
            return_hours=row.get("return_hours"),
            grid_limits=row.get("grid_limits", ()),
            offer=row.get("offer"),
            price_stop=row.get("price_stop") is True,
        )
        for row in context["days"]
    )


def tomorrow_total(context: Mapping[str, Any]) -> float | None:
    """The total of tomorrow an email with this context showed."""
    return figure(report_days(context)[-1]).value


def present_report(
    context: dict[str, object],
    *,
    prepared_at: datetime,
    stale: bool,
) -> ForecastReport:
    report_interval = cast(
        int, context.get("resolution_minutes", DEFAULT_FORECAST_INTERVAL_MINUTES)
    )
    return ForecastReport(
        tenant_id=cast(int, context["tenant_id"]),
        workspace_name=cast(str, context["workspace_name"]),
        region_id=cast(int, context["region_id"]),
        open_losses=open_loss_prompts(
            cast(list[Mapping[str, Any]], context.get("open_losses", []))
        ),
        plant_name=cast(str, context["plant_name"]),
        show_plant_id=cast(bool, context["show_plant_id"]),
        timezone=cast(str, context["timezone"]),
        prepared_at=prepared_at,
        latest_usable_production_day=date.fromisoformat(latest)
        if isinstance(latest := context.get("latest_usable_production_day"), str)
        else None,
        old_production_day=decode_optional_day(context.get("old_production_day")),
        assumed_state=AssumedState.from_dict(state)
        if isinstance(state := context.get("assumed_state"), Mapping)
        else None,
        plant_back_at=datetime.fromisoformat(back_at)
        if isinstance(back_at := context.get("plant_back_at"), str)
        else None,
        update_lead=cast(str, context.get("update_lead", "")),
        update_details=tuple(cast(list[str], context.get("update_details", []))),
        only_today_changed=context.get("only_today_changed") is True,
        previous_total=cast(float | None, context.get("previous_total_mwh")),
        later_mail_by=datetime.fromisoformat(later)
        if isinstance(later := context.get("later_mail_by"), str)
        else None,
        days=report_days(context),
        display_units=DisplayUnits.from_payload(
            cast(Mapping[str, Any] | None, context.get("display_units"))
        ),
        stale=stale,
        provisional_record_days=cast(int | None, context.get("provisional_record_days")),
        resolution_minutes=report_interval,
        today_provisional=context.get("today_provisional") is True,
        outages_unchecked_since=datetime.fromisoformat(unchecked)
        if isinstance(unchecked := context.get(OUTAGES_UNCHECKED_SINCE), str)
        else None,
        last_mail=LastMailNote(last_mail["text"], last_mail["state"] == LastMailState.ENDS)
        if isinstance(last_mail := context.get("last_mail"), dict)
        else None,
        missing_forecast=Step(**step)
        if isinstance(step := context.get("missing_forecast"), dict)
        else None,
        in_preparation=context.get("in_preparation") is True,
        details_to_check=Step(**to_check)
        if isinstance(to_check := context.get("details_to_check"), dict)
        else None,
    )
