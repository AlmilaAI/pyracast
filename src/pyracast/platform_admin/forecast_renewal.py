"""What is left of earlier forecast methods, and its renewal for all plants or for one."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import groupby
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.db import DatabaseError
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy, ngettext, npgettext
from django.views.decorators.http import require_POST

from pyracast.background.lease import holding
from pyracast.errors import DomainError, ErrorCode, retryable_database_code
from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.models import (
    RequestOrigin,
    RequestStatus,
    RetrospectiveRefusalReason,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from pyracast.method_forecasts.other_versions import other_version_days
from pyracast.method_forecasts.retrospective import (
    MAX_UNITS,
    Selection,
    first_day_with_history,
    issue_keys,
    read_selection,
    refused_units,
    selection_plant,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_progress import (
    FINISH_GAPS,
    rounded_minutes,
    time_left,
)
from pyracast.method_forecasts.weather_history_state import active_feeds
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    Plant,
    ProductionObservation,
)
from pyracast.regions.models import Region
from pyracast.update_clock import update_windows

from .retrospective_labels import DAY_TAKES, duration_label, reason_label

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

DAY = timedelta(days=1)
PANEL = "past-forecasts"
FAULTS = (MethodIssueStatus.METHOD_ERROR, MethodIssueStatus.ATTEMPTS_EXHAUSTED)
KEEPS_THE_DAY = frozenset((*FAULTS, RetrospectiveRefusalReason.INVALID_EVIDENCE))
SHORT_RECORD = (MethodIssueStatus.SHORT_METER_HISTORY, MethodIssueStatus.SHORT_ANALOG_HISTORY)
BLOCKS = {
    "not_now": gettext_lazy("The plant cannot be calculated at present"),
    "no_weather": gettext_lazy("No stored weather data for this location"),
    "weather_arriving": gettext_lazy("Weather data for this location is still arriving"),
}


@dataclass(frozen=True)
class Run:
    """The newest calculation of a plant that a person started."""

    is_open: bool
    total: int
    done: int
    calculated: int
    # Calculated days that are left again: an earlier method did the work.
    outdated: int
    refused: Mapping[date, str]


@dataclass(frozen=True)
class PlantDays:
    plant: Plant
    left: frozenset[date]
    selection: Selection | None = None
    run: Run | None = None
    # Another calculation than `run` is open.
    busy: bool = False
    # Why no day of the plant can be calculated yet.
    block: str = ""
    missing: frozenset[date] = frozenset()
    # Refused days without any forecast; the page of one plant lists them with its calculation.
    empty: Mapping[date, str] = field(default_factory=dict)

    @property
    def running(self) -> bool:
        return self.run is not None and self.run.is_open

    @property
    def waits(self) -> bool:
        return bool(self.block) or self.running or self.busy

    @property
    def out_of_reach(self) -> dict[date, str]:
        """Days left whose records or weather never allow a forecast."""
        selection = self.selection
        if self.block or selection is None:
            return {}
        history = first_day_with_history(selection.facts, selection.capacity)
        calculable = _first_calculable_day(selection)
        return {
            day: "short_meter_history" if day < history else "too_few_members"
            for day in self.left
            if day < calculable
        }

    @property
    def renewed(self) -> int:
        return 0 if self.run is None else self.run.calculated - self.run.outdated

    @property
    def kept(self) -> dict[date, str]:
        """Days that a fault or invalid records left as they were at the newest calculation."""
        if self.run is None or self.run.outdated:
            return {}
        tried = self.left - self.out_of_reach.keys()
        return {
            day: reason
            for day, reason in self.run.refused.items()
            if day in tried and reason in KEEPS_THE_DAY
        }

    @property
    def renewable(self) -> frozenset[date]:
        """Days left that a press asks for; those out of reach only lose their old forecast."""
        if self.waits or self.selection is None or (period := self.selection.period) is None:
            return frozenset()
        return frozenset(day for day in self.left if day >= period.first)

    @property
    def fresh(self) -> frozenset[date]:
        return self.renewable - self.kept.keys() - self.out_of_reach.keys()

    @property
    def startable(self) -> frozenset[date]:
        if self.left:
            return self.renewable
        return frozenset() if self.waits else self.missing


def _first_calculable_day(selection: Selection) -> date:
    return max(
        SINGLE_RUNS_FROM.date() + 2 * DAY,
        first_day_with_history(selection.facts, selection.capacity),
    )


def _latest_runs(left: Mapping[int, frozenset[date]]) -> tuple[dict[int, Run], set[int]]:
    """The newest run of each plant, and the plants where another calculation is open."""
    newest = list(
        RetrospectiveRequest.objects.filter(
            plant__in=left, origin=RequestOrigin.MANUAL, withdrawal__isnull=True
        )
        .order_by("plant_id", "-created_at", "-pk")
        .distinct("plant_id")
        .values_list("pk", flat=True)
    )
    calculated = (UnitOutcome.COMPUTED, UnitOutcome.REPLACED)
    outdated = Counter(
        plant
        for plant, day in RetrospectiveUnit.objects.filter(
            request__in=newest,
            outcome__in=calculated,
            target_date__in=frozenset[date]().union(*left.values()),
        ).values_list("request__plant_id", "target_date")
        if day in left[plant]
    )
    refused: defaultdict[int, dict[date, str]] = defaultdict(dict)
    for plant, day, reason in (
        RetrospectiveUnit.objects.filter(request__in=newest, outcome=UnitOutcome.NOT_COMPUTED)
        .exclude(reason=RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
        .values_list("request__plant_id", "target_date", "reason")
    ):
        refused[plant][day] = reason
    work = ~Q(units__outcome=UnitOutcome.ALREADY_THERE)
    runs = {
        plant: Run(
            status == RequestStatus.OPEN,
            total,
            done,
            days,
            outdated[plant],
            refused[plant],
        )
        for plant, status, total, done, days in RetrospectiveRequest.objects.filter(pk__in=newest)
        .annotate(
            total=Count("units", filter=work),
            done=Count("units", filter=work & Q(units__status=UnitStatus.DONE)),
            calculated=Count("units", filter=Q(units__outcome__in=calculated)),
        )
        .values_list("plant_id", "status", "total", "done", "calculated")
    }
    busy = set(
        RetrospectiveRequest.objects.filter(plant__in=left, status=RequestStatus.OPEN)
        .exclude(pk__in=newest)
        .values_list("plant_id", flat=True)
    )
    return runs, busy


def _empty_days(
    runs: Mapping[int, Run], left: Mapping[int, frozenset[date]]
) -> dict[int, dict[date, str]]:
    refused = {
        (plant, day) for plant, run in runs.items() for day in run.refused if day not in left[plant]
    }
    if not refused:
        return {}
    filled = set(
        MethodIssue.objects.customer_visible()
        .filter(
            plant__in={plant for plant, _day in refused},
            target_date__in={day for _plant, day in refused},
            status=MethodIssueStatus.ISSUED,
        )
        .values_list("plant_id", "target_date")
    )
    return {
        plant: {
            day: reason
            for day, reason in run.refused.items()
            if (plant, day) in refused and (plant, day) not in filled
        }
        for plant, run in runs.items()
    }


def _weather() -> dict[tuple[object, object], bool]:
    """The points with weather, and whether their earlier days are in."""
    return {
        (latitude, longitude): complete is not None
        for latitude, longitude, complete in active_feeds().values_list(
            "latitude", "longitude", "entry_complete_at"
        )
    }


def _block(selection: Selection | None, weather: Mapping[tuple[object, object], bool]) -> str:
    if selection is None or selection.period is None:
        return "not_now"
    region = selection.plant.region
    point = (coordinate_decimal(region.latitude), coordinate_decimal(region.longitude))
    if (complete := weather.get(point)) is None:
        return "no_weather"
    return "" if complete else "weather_arriving"


def all_plants(now: datetime) -> list[PlantDays]:
    """The plants with a day left or a run of their own, ordinary workspaces first."""
    plants = list(
        Plant.objects.active()
        .select_related("region__tenant", "current_configuration")
        .order_by("region__tenant__is_internal", "name", "pk")
    )
    ids = [plant.pk for plant in plants]
    left = other_version_days(ids)
    runs, busy = _latest_runs(left)
    empty = _empty_days(runs, left)
    weather = _weather()
    rows = []
    for plant in plants:
        if not left[plant.pk] and plant.pk not in runs:
            continue
        selection = read_selection(plant, now) if left[plant.pk] else None
        rows.append(
            PlantDays(
                plant,
                left[plant.pk],
                selection,
                runs.get(plant.pk),
                plant.pk in busy,
                _block(selection, weather),
                empty=empty.get(plant.pk, {}),
            )
        )
    return rows


def _missing_days(selection: Selection | None) -> frozenset[date]:
    """The days without a forecast, except those that the same records cannot give one."""
    if selection is None or (period := selection.period) is None:
        return frozenset()
    plant = selection.plant
    newer_production = ProductionObservation.objects.filter(
        plant=plant,
        is_current=True,
        starts_at__lt=OuterRef("slot_at"),
        created_at__gt=OuterRef("finished_at"),
    )
    impossible = (
        refused_units(plant)
        .filter(request__facts=selection.facts, request__capacity=selection.capacity)
        .exclude(reason__in=FAULTS)
        .exclude(Exists(newer_production), reason__in=SHORT_RECORD)
    )
    issued = issue_keys(plant).filter(status=MethodIssueStatus.ISSUED)
    taken = {
        *issued.values_list("target_date", flat=True),
        *impossible.values_list("target_date", flat=True),
    }
    first = max(period.first, _first_calculable_day(selection))
    span = (period.last - first).days + 1
    return frozenset(first + offset * DAY for offset in range(span)) - taken


def one_plant(plant: Plant, selection: Selection | None) -> PlantDays:
    left = other_version_days([plant.pk])
    runs, busy = _latest_runs(left)
    return PlantDays(
        plant,
        left[plant.pk],
        selection,
        runs.get(plant.pk),
        plant.pk in busy,
        _block(selection, _weather()),
        _missing_days(selection),
    )


def days_left() -> int:
    ids = list(Plant.objects.active().values_list("pk", flat=True))
    return sum(map(len, other_version_days(ids).values()))


def _plant_name(plant: Plant) -> str:
    return plant.name or plant.region.name


def _plant_url(plant: Plant) -> str:
    return reverse("admin:workspace_retrospective", args=(plant.region_id,))


def _ranges(days: Iterable[date]) -> list[tuple[date, date]]:
    runs = groupby(enumerate(sorted(days)), key=lambda item: item[1].toordinal() - item[0])
    spans = [[day for _index, day in run] for _key, run in runs]
    return [(span[0], span[-1]) for span in spans]


def _reason(code: str) -> StrOrPromise:
    return BLOCKS.get(code) or reason_label(code)


def _reasons(of_plants: Iterable[tuple[Plant, Mapping[date, str]]]) -> dict[str, Any] | None:
    """The days counted by reason, and listed for each plant."""
    counts: Counter[str] = Counter()
    rows = []
    for plant, reasons in of_plants:
        by_reason: defaultdict[str, list[date]] = defaultdict(list)
        for day, code in reasons.items():
            by_reason[code].append(day)
        for code, days in by_reason.items():
            counts[code] += len(days)
            rows.append(
                {
                    "name": _plant_name(plant),
                    "url": _plant_url(plant),
                    "reason": _reason(code),
                    "ranges": _ranges(days),
                }
            )
    if not rows:
        return None
    return {
        "count": counts.total(),
        "reasons": ", ".join(f"{_reason(code)} ({count})" for code, count in counts.most_common()),
        "rows": rows,
    }


def _time_left(running: Sequence[PlantDays], now: datetime) -> str:
    units = RetrospectiveUnit.objects.filter(
        request__plant__in=[row.plant.pk for row in running], request__status=RequestStatus.OPEN
    )
    if not units.filter(holding(UnitStatus.RUNNING, now)).exists():
        return ""
    newest = (
        units.filter(status=UnitStatus.DONE)
        .exclude(outcome=UnitOutcome.ALREADY_THERE)
        .order_by("-finished_at", "-pk")
        .values_list("finished_at", flat=True)[: FINISH_GAPS + 1]
    )
    remaining = sum(row.run.total - row.run.done for row in running if row.run is not None)
    finishes = cast("tuple[datetime, ...]", tuple(reversed(newest)))
    minutes = time_left(now, remaining, finishes, update_windows(now, DAY))
    return "" if minutes is None else duration_label(minutes)


def panel(rows: Sequence[PlantDays], now: datetime) -> dict[str, Any]:
    running = [row for row in rows if row.running]
    resting = [row for row in rows if not row.running]
    renewable = [row for row in resting if row.renewable]
    kept = _reasons((row.plant, row.kept) for row in resting)
    out_of_reach = _reasons((row.plant, row.out_of_reach) for row in resting)
    blocked = _reasons(
        (row.plant, dict.fromkeys(row.left, row.block)) for row in resting if row.block
    )
    empty = _reasons((row.plant, row.empty) for row in resting)
    days = sum(len(row.renewable) for row in renewable)
    with_fresh = [row for row in renewable if row.fresh]
    count = len(with_fresh)
    return {
        "running": [
            {
                "name": _plant_name(row.plant),
                "url": _plant_url(row.plant),
                "done": row.run.done,
                "total": row.run.total,
            }
            for row in running
            if row.run is not None
        ],
        "done": sum(row.run.done for row in running if row.run is not None),
        "total": sum(row.run.total for row in running if row.run is not None),
        "time_left": _time_left(running, now) if running else "",
        "days": days,
        "fresh": sum(len(row.fresh) for row in with_fresh),
        "only_kept": all(row.renewable <= row.kept.keys() for row in renewable),
        "places": npgettext("past forecasts", "at %(count)s plant", "at %(count)s plants", count)
        % {"count": count},
        "duration": duration_label(rounded_minutes(DAY_TAKES * days)) if days else "",
        "out_of_reach": out_of_reach,
        "blocked": blocked,
        "busy": [_plant_name(row.plant) for row in resting if row.busy and row.left],
        "kept": kept,
        "renewed": sum(row.renewed for row in resting),
        "tried": any(row.renewed or row.run.refused for row in resting if row.run is not None),
        "empty": empty,
        "listed": [
            item
            for group in (kept, out_of_reach, blocked, empty)
            if group is not None
            for item in group["rows"]
        ],
        "left": any(row.left for row in rows),
    }


def all_plants_panel(now: datetime) -> dict[str, Any]:
    return {**panel(all_plants(now), now), "action": reverse("admin:workspace_renew_all")}


def plant_panel(
    region_id: int, selection: Selection | None, now: datetime
) -> dict[str, Any] | None:
    """None where the plant has nothing to renew, to calculate or to report."""
    if (plant := selection_plant(region_id)) is None:
        return None
    row = one_plant(plant, selection)
    missing = 0 if row.left else len(row.missing)
    if not (row.left or missing or row.run):
        return None
    return {
        **panel([row], now),
        "action": reverse("admin:workspace_renew_plant", args=(region_id,)),
        "missing": missing,
        "missing_blocked": _reason(row.block) if missing and row.block else "",
    }


def _start(actor: User, row: PlantDays, now: datetime) -> bool:
    """False where the plant changed meanwhile; an open calculation is as good as a new one."""
    selection, days = row.selection, row.startable
    if selection is None or selection.period is None or not days:
        return True
    last = max(days)
    try:
        start_retrospective(
            actor,
            row.plant.region_id,
            max(min(days), last - (MAX_UNITS - 1) * DAY),
            last,
            selection.period.times,
            expected_facts=selection.facts.pk,
            expected_capacity=selection.capacity.pk,
            now=now,
        )
    except DomainError as refusal:
        return refusal.code == ErrorCode.PENDING_REQUEST_LIMIT
    except DatabaseError as error:
        if retryable_database_code(error) is None:
            raise
        return False
    return True


def _start_all(request: HttpRequest, rows: Iterable[PlantDays], now: datetime) -> None:
    actor = cast("User", request.user)
    if refused := [row for row in rows if not _start(actor, row, now)]:
        messages.warning(
            request,
            ngettext(
                "%(count)s plant was being changed and was not started. Try again in a moment.",
                "%(count)s plants were being changed and were not started. Try again in a moment.",
                len(refused),
            )
            % {"count": len(refused)},
        )


@require_POST
def renew_all(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    _start_all(request, all_plants(now), now)
    return redirect(f"{reverse('admin:workspace_operations')}#{PANEL}")


@require_POST
def renew_plant(request: HttpRequest, region_id: int) -> HttpResponse:
    now = timezone.now()
    get_object_or_404(Region.objects.active(), pk=region_id)
    if (plant := selection_plant(region_id)) is not None:
        _start_all(request, [one_plant(plant, read_selection(plant, now))], now)
    return redirect("admin:workspace_retrospective", region_id)
