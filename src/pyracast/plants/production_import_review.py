"""What the reading of a production file tells the person who sent it."""

from typing import Literal, NotRequired, TypedDict

from pyracast.energy import EnergyInputUnit
from pyracast.plants.models import MeasurementBasis, SensorQuantity

# A stored review may name a cause that has since left this list.
type RefusalCode = Literal[
    "column_without_heading",
    "empty_file",
    "file_limits",
    "formula_column",
    "no_production_column",
    "no_times",
    "no_unit_fits",
    "no_valid_rows",
    "repeated_heading",
    "sheets_differ",
    "sun_offset_exceeded",
    "unreadable_file",
    "unsupported_interval",
    "wrong_meter_basis",
    "zero_power_ceiling",
]
type ShownWarning = Literal["sun_offset_warning", "timestamp_edge_sun_mismatch"]
type AdministrationWarning = Literal["plateau", "sun_check_skipped"]
type Question = Literal["column", "light_column", "timestamp_edge", "unit"]
type FindingKind = Literal["above_capacity", "spike", "frozen", "night_output", "no_production"]


class NamedDays(TypedDict):
    count: int
    days: int
    first_days: list[str]


class Findings(TypedDict, total=False):
    above_capacity: NamedDays
    spike: NamedDays
    frozen: NamedDays
    night_output: NamedDays
    no_production: NamedDays


class Period(TypedDict):
    first_day: str
    last_day: str


class FilePeriod(Period):
    days: int


class ProducingRow(TypedDict, total=False):
    raw: str
    start: str
    end: str
    value: str


class ColumnOption(TypedDict):
    column: str
    non_empty: int
    samples: list[str]
    example_producing_row: ProducingRow
    inferred_unit: EnergyInputUnit | Literal[""]
    unit_choices: list[EnergyInputUnit]
    fits_capacity: bool
    refusal_code: NotRequired[Literal["formula_column", "no_unit_fits"]]


class SensorSummary(TypedDict):
    quantity: SensorQuantity
    plane: str
    column: str
    interval_minutes: int | None
    first_day: str
    last_day: str
    coverage_percent: int


class Sample(TypedDict):
    raw: str
    start: str
    end: str
    energy_mwh: float


class DaylightPoint(TypedDict):
    start: str
    end: str
    power_mw: float


class DaylightSample(TypedDict):
    day: str
    day_start: str
    day_end: str
    sunrise: str
    sunset: str
    interval_minutes: int
    explicit: bool
    base_edge: Literal["start", "end", ""]
    points: list[DaylightPoint]


class _ReviewFacts(TypedDict, total=False):
    refusal_code: RefusalCode
    mixed_days: NamedDays
    file_basis: MeasurementBasis
    interval_minutes: int | None
    interval_lengths: list[int]
    period: FilePeriod
    timezone: str
    measurement_basis: str
    questions: list[Question]
    column_options: list[ColumnOption]
    light_options: list[str]
    column: str
    file_unit: str
    timestamp_edge: str
    offset_minutes: int
    offset_periods: list[Period]
    findings: Findings
    standing_still: int
    sensors: list[SensorSummary]
    samples: list[Sample]
    daylight_sample: DaylightSample
    duplicates: int
    gap_intervals: int
    incomplete_hours: int
    refused: int
    refused_by_reason: dict[str, int]
    writable: int
    unchanged: int
    displaced_typed: int
    displaced_imported: int
    displaced_earlier_entered: int
    displaced_meter: int


class CustomerReview(_ReviewFacts, total=False):
    warnings: list[ShownWarning]


class Review(_ReviewFacts, total=False):
    warnings: list[ShownWarning | AdministrationWarning]
    capacity_min_mw: float | None
    capacity_max_mw: float | None
    night_zeroed: int
    daylight_rest_zeroed: int


class CustomerProgress(TypedDict, total=False):
    days_total: int
    days_done: int
    written: int
    unchanged: int
    refused: int
    refused_by_reason: dict[str, int]
    gap_intervals: int
    sensor_readings: int


class Progress(CustomerProgress, total=False):
    fingerprints: dict[str, str]
