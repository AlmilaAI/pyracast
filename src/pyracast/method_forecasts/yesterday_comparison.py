"""Stored rounds of the day itself, calculated with and without the readings of yesterday."""

import logging
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.db.models import Prefetch

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasSnapshot, EpiasSourceKind, carries_reading
from pyracast.plants.capacity import capacity_rows, covering
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.measurements import meter_configurations_at, select_configuration_meter
from pyracast.plants.models import (
    FAILED_VERSIONS,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantCapacityRow,
    PlantConfiguration,
)
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from pyracast.update_clock import is_refresh_slot

from . import issue as issues
from . import yesterday
from .inputs import (
    Prepared,
    RecordedCall,
    SharedWork,
    prepare,
    recorded_call,
    recorded_inputs_match,
)
from .learnt_readings import LiveReadings

DAY = timedelta(days=1)
# A share of the AC power: an hour that moves by more is looked at by hand.
MOVED_FAR = 0.20
NOON_HOURS = range(8, 18)
# Beside the reasons of `Refusal`: such a round has no question about yesterday.
NOT_ASKED = "not_asked"
logger = logging.getLogger(__name__)

type Powers = Mapping[datetime, float]


@dataclass(frozen=True)
class ComparedHour:
    starts_at: datetime
    ordinary_mw: float
    knowing_mw: float | None
    reading_mwh: float | None
    cap_mw: float

    @property
    def moved_far(self) -> bool:
        return (
            self.knowing_mw is not None
            and abs(self.knowing_mw - self.ordinary_mw) > MOVED_FAR * self.cap_mw
        )


@dataclass(frozen=True)
class ComparedRound:
    issue_id: int
    plant_id: int
    day: date
    issued_at: datetime
    # Which of the two forecasts the plant was given, and whether its record gives it again.
    knew_yesterday: bool
    inputs_match: bool
    reproduced: bool
    why_refused: str | None
    # The first time that so many hours of yesterday stood in a file of the provider.
    files_of_yesterday: tuple[tuple[datetime, int], ...]
    hours: tuple[ComparedHour, ...]


@dataclass(frozen=True)
class Score:
    rounds: int
    hours: int
    read_mwh: float
    ordinary_miss_mwh: float
    knowing_miss_mwh: float


def stored_rounds(plant_id: int, first: date, last: date) -> list[MethodIssue]:
    rows = (
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            version=OPEN_BLEND_V7,
            target_date__range=(first, last),
        )
        .select_related("configuration", "facts", "capacity", "plant__region__tenant")
        .prefetch_related(
            Prefetch(
                "capacity__rows",
                PlantCapacityRow.objects.prefetch_related("arrays", "stations"),
            )
        )
        .order_by("target_date", "slot_at", "pk")
    )
    zone = ZoneInfo(MARKET_ZONE.key)
    return [
        row
        for row in rows
        if row.target_date == row.reference_at.astimezone(zone).date()
        and is_refresh_slot(row.reference_at)
    ]


def powers_of(row: MethodIssue) -> Powers:
    return {datetime.fromisoformat(step["start"]): step["power_mw"] for step in row.steps or []}


def prepared_again(
    call: RecordedCall,
    day: date,
    read_through: date | None,
    shared: SharedWork,
    live_readings: LiveReadings = LiveReadings.BY_RULE,
) -> Prepared:
    """From the records as they were known to the round, but judged now."""
    return prepare(
        call.site,
        call.as_of,
        {},
        target_days=(day,),
        meter_known_by=call.meter_known_by,
        weather_ids=call.weather_ids,
        centre_runs=call.centre_runs,
        read_through=read_through,
        live_readings=live_readings,
        shared=shared,
    )


def powers_again(row: MethodIssue, call: RecordedCall, prepared: Prepared) -> Powers:
    """Of the ordinary forecast of the row's day, by the fit that the row records."""
    (again,) = issues.compute_rows(
        call.site,
        cast(PlantConfiguration, row.configuration),
        prepared,
        lambda: 0.0,
        label=row.slot_at,
        recorded=call.calculation,
    )
    if again.status != MethodIssueStatus.ISSUED or again.diagnostics.get(FAILED_VERSIONS):
        raise ValueError("The forecast was not calculated again.")
    return powers_of(again)


def _knowing(row: MethodIssue, call: RecordedCall, shared: SharedWork) -> Powers | str:
    """Or why the round has none."""
    if yesterday.may_teach(call.site, row.target_date, call.as_of) is None:
        return NOT_ASKED
    prepared = prepared_again(call, row.target_date, row.target_date - DAY, shared)
    if why := yesterday.unreadable(prepared):
        return why.value
    again = issues.row_that_knows_yesterday(
        call.site,
        cast(PlantConfiguration, row.configuration),
        prepared,
        lambda: 0.0,
        label=row.slot_at,
        recorded=call.calculation,
    )
    return powers_of(again) if isinstance(again, MethodIssue) else again.value


def _readings(row: MethodIssue, now: datetime) -> dict[datetime, float]:
    """As filed until now, without the hours of a recorded outage."""
    start, end = local_day_bounds(row.target_date, MARKET_ZONE.key)
    hours, _ = select_configuration_meter(
        meter_configurations_at(row.plant, now),
        start,
        end,
        now,
        measurement_basis=cast(PlantConfiguration, row.configuration).measurement_basis,
    )
    return {hour.starts_at: hour.energy_mwh for hour in hours}


def _files_of_yesterday(row: MethodIssue) -> tuple[tuple[datetime, int], ...]:
    files = (
        EpiasSnapshot.objects.filter(
            carries_reading(),
            connection__plant_id=row.plant_id,
            target_date=row.target_date - DAY,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
        )
        .order_by("available_at", "pk")
        .values_list("available_at", "readings")
    )
    first: dict[int, datetime] = {}
    for at, readings in files:
        read = sum(reading.get("total_mwh") is not None for reading in readings)
        first.setdefault(read, at)
    return tuple((at, read) for read, at in first.items())


def compared_round(row: MethodIssue, now: datetime, shared: SharedWork) -> ComparedRound:
    row.facts.plant = row.plant
    call = recorded_call(row)
    day, stored = row.target_date, powers_of(row)
    replay = call.prepare(shared=shared)
    (published,) = issues.compute(replay.calculation(row.version), replay, (day,))
    reproduced = (
        published.status == "issued"
        and {hour.start: hour.power_mw for hour in published.hours} == stored
    )
    knew = call.read_through is not None
    ordinary: Powers = stored
    knowing: Powers | None = stored
    why: str | None = None
    if knew:
        ordinary = powers_again(row, call, prepared_again(call, day, None, shared))
    elif isinstance(answer := _knowing(row, call, shared), str):
        knowing, why = None, answer
    else:
        knowing = answer
    readings = _readings(row, now)
    cap = method_cap_mw(
        covering(capacity_rows(row.capacity), day),
        cast(PlantConfiguration, row.configuration).measurement_basis,
    )
    return ComparedRound(
        issue_id=row.pk,
        plant_id=row.plant_id,
        day=day,
        issued_at=row.issued_at,
        knew_yesterday=knew,
        inputs_match=recorded_inputs_match(row, replay),
        reproduced=reproduced,
        why_refused=why,
        files_of_yesterday=_files_of_yesterday(row),
        hours=tuple(
            ComparedHour(
                start,
                ordinary[start],
                knowing[start] if knowing else None,
                readings.get(start),
                cap,
            )
            for start in stored
        ),
    )


def compared_rounds(
    plant_id: int, first: date, last: date, now: datetime
) -> Iterator[ComparedRound | MethodIssue]:
    """A round that cannot be calculated comes back as it is stored, and stops no other."""
    shared, day = SharedWork(), None
    for row in stored_rounds(plant_id, first, last):
        if row.target_date != day:
            shared, day = SharedWork(), row.target_date
        try:
            yield compared_round(row, now, shared)
        except Exception as error:
            logger.warning(
                "yesterday_comparison_failed issue=%s reason=%s", row.pk, type(error).__name__
            )
            yield row


def score(rounds: Iterable[ComparedRound], clock: Sequence[int] = range(24)) -> Score:
    """Of the hours that were still ahead of a round which could know yesterday; a day counts as
    often as it had rounds, in both forecasts alike."""
    counted = [
        [
            (hour.ordinary_mw, hour.knowing_mw, hour.reading_mwh)
            for hour in compared.hours
            if hour.knowing_mw is not None
            and hour.reading_mwh is not None
            and hour.starts_at >= compared.issued_at
            and hour.starts_at.astimezone(MARKET_ZONE).hour in clock
        ]
        for compared in rounds
    ]
    hours = [hour for held in counted for hour in held]
    return Score(
        rounds=sum(map(bool, counted)),
        hours=len(hours),
        read_mwh=sum(read for _, _, read in hours),
        ordinary_miss_mwh=sum(abs(ordinary - read) for ordinary, _, read in hours),
        knowing_miss_mwh=sum(abs(knowing - read) for _, knowing, read in hours),
    )


def refusals(rounds: Iterable[ComparedRound]) -> Counter[str]:
    return Counter(compared.why_refused or "used" for compared in rounds)
