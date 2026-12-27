import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection, EpiasSnapshot
from pyracast.method_forecasts.as_issued_reads import day_ahead_decision_cutoff
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import Prepared, recorded_call
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from tests.support.domain import System
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.meter_periods import meter_source
from tests.support.method_issues import (
    FACTS,
    LIVE_SLOT,
    VERSION,
    accept_any_record,
    enrol_capacity,
    enroll,
    for_days,
    neutral_plant,
    pending_slot,
    recorded_access,
    sample_stages,
    weather_transport,
)
from tests.support.morning import hold_run
from tests.support.provisional_measurements import acquisition

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import (
        DayForecast,
        DayStatus,
        HourForecast,
        MethodInput,
        MethodOutput,
    )
    from pyracast.shared_correction.base_record import BaseRecord

CANDIDATE = "open-blend-v6"
READ_AT = datetime(2026, 12, 2, 10, tzinfo=UTC)
FIRST = date(2026, 11, 29)
SECOND = date(2026, 11, 30)
MISSED = date(2026, 12, 1)
AFTER_SLOT = datetime(2026, 11, 29, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

type Method = Callable[["MethodInput"], "MethodOutput"]
type Reshape = Callable[[tuple["DayForecast", ...]], tuple["DayForecast", ...]]


def prepare_recorded_issue(
    row: MethodIssue,
    *,
    capacity: PlantCapacity | None = None,
    incident_revision_ids: list[int] | None = None,
) -> Prepared:
    return recorded_call(row, capacity=capacity).prepare(
        incident_revision_ids=incident_revision_ids
    )


def local_hour(day: date, index: int, zone: str = "Europe/Istanbul") -> datetime:
    start, _ = local_day_bounds(day, zone)
    return start + index * HOUR


def hourly_method(
    name: str,
    calls: list[MethodInput] | None,
    *,
    share: float = 1.0,
    status_on: dict[date, DayStatus] | None = None,
    reshape: Reshape | None = None,
) -> Method:
    """Issues `share` of the export limit over local hours 9 to 14 of each day with two members;
    `calls` keeps every input it receives."""
    from pyracast.forecast_method.contract import (
        DayDiagnostics,
        DayForecast,
        HourForecast,
        MethodOutput,
    )

    def hours(day: date, inputs: MethodInput) -> tuple[HourForecast, ...]:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        limit = next(
            fact.export_limit_mw
            for fact in reversed(inputs.plant.facts_by_date)
            if fact.first_day <= day
        )
        count = (end - start) // HOUR
        return tuple(
            HourForecast(start + index * HOUR, limit * share if 9 <= index < 15 else 0.0, "blend")
            for index in range(count)
        )

    def forecast(inputs: MethodInput) -> MethodOutput:
        if calls is not None:
            calls.append(inputs)
        days = []
        for day in inputs.target_days:
            used = tuple(
                member
                for member in Member
                if any(run.member == member and run.day == day for run in inputs.runs)
            )
            status: DayStatus = "issued" if len(used) >= 2 else "too_few_members"
            status = (status_on or {}).get(day, status)
            issued = hours(day, inputs) if status == "issued" else ()
            diagnostics = DayDiagnostics(
                dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30
            )
            days.append(
                DayForecast(
                    day, status, used, issued, diagnostics, stages=sample_stages(len(issued))
                )
            )
        shaped = tuple(days) if reshape is None else reshape(tuple(days))
        return MethodOutput(name, shaped)

    return forecast


class NewBase(Protocol):
    def __call__(self, record: BaseRecord, days: Sequence[date] | None = None) -> MethodOutput: ...


def short_record_method(
    calls: list[MethodInput], record_days: int, *, level: float = 1.0, **options: Any
) -> NewBase:
    from pyracast.shared_correction.version import NewBaseDiagnostics

    def counted(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
        return tuple(
            replace(
                day,
                diagnostics=NewBaseDiagnostics(
                    **vars(day.diagnostics) | {"levels": dict.fromkeys(day.members_used, level)},
                    record_days=record_days,
                ),
            )
            for day in days
        )

    method = hourly_method(CANDIDATE, calls, share=0.25, reshape=counted, **options)

    def answer(record: BaseRecord, days: Sequence[date] | None = None) -> MethodOutput:
        asked = record.target_days if days is None else tuple(days)
        return method(replace(record.inputs, target_days=asked))

    return answer


def use_reserve(
    monkeypatch: pytest.MonkeyPatch, method: Callable[[BaseRecord, Sequence[date]], MethodOutput]
) -> None:
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.calculation import Calculation

    other = issue.forecast

    def forecast(
        calculation: Calculation, prepared: Prepared, days: tuple[date, ...]
    ) -> MethodOutput:
        if calculation.version == CANDIDATE:
            return method(prepared.record, days)
        return other(calculation, prepared, days)

    monkeypatch.setattr(issue, "forecast", forecast)


@dataclass
class ReplayPlant:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    configuration: PlantConfiguration
    connection: EpiasConnection
    monkeypatch: pytest.MonkeyPatch
    issued_calls: list[MethodInput] = field(default_factory=list)
    candidate_calls: list[MethodInput] = field(default_factory=list)

    def at(self, moment: datetime) -> None:
        self.monkeypatch.setattr(timezone, "now", lambda: moment)

    def register(self, *, share: float = 0.5, **candidate: Any) -> None:
        self.issue_with(hourly_method(VERSION, self.issued_calls))
        self.candidate_with(
            hourly_method(CANDIDATE, self.candidate_calls, share=share, **candidate)
        )

    def issue_with(self, method: Method) -> None:
        accept_any_record(self.monkeypatch)
        self._use(VERSION, method)

    def candidate_with(self, method: Method) -> None:
        self._use(CANDIDATE, method)

    def _use(self, version: str, method: Method) -> None:
        from pyracast.method_forecasts import issue
        from pyracast.method_forecasts.calculation import Calculation

        other = issue.forecast

        def forecast(
            calculation: Calculation, prepared: Prepared, days: tuple[date, ...]
        ) -> MethodOutput:
            if calculation.version != version:
                return other(calculation, prepared, days)
            return method(for_days(prepared, days))

        self.monkeypatch.setattr(issue, "forecast", forecast)

    def morning(self, at: datetime = LIVE_SLOT) -> None:
        from pyracast.method_forecasts.runtime import deliver_method_issue

        self.at(at)
        deliver_method_issue(pending_slot(self.plant, at).pk)

    def issue_on(self, day: date) -> MethodIssue:
        return MethodIssue.objects.get(plant=self.plant, target_date=day, slot_at=LIVE_SLOT)

    def meters(
        self,
        day: date,
        *,
        kind: str = "settlement_injection",
        value: str = "19",
        collected_at: datetime | None = None,
    ) -> EpiasSnapshot:
        source = (self.configuration, self.connection)
        values: list[str | None] = [value] * 24
        if collected_at is None:
            return acquisition(source, kind, day=day, values=values)
        return acquisition(
            source,
            kind,
            day=day,
            values=values,
            collected_at=collected_at,
            available_at=collected_at,
        )

    def named_runs(self, day: date, members: tuple[Member, ...], fetched: datetime) -> None:
        slot = datetime.combine(day - DAY, time(5, 40), UTC)
        for member in members:
            hold_run(member, gate_run(member, slot), fetched)

    def outage(
        self,
        start: datetime,
        end: datetime | None,
        *,
        recorded_at: datetime,
        effect: str = "plant_stopped",
        panels_mw: float | None = None,
        stations_out: Sequence[int] = (),
    ) -> PlantIncident:
        self.at(recorded_at)
        return save_incident(
            WorkspaceMember(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            kind="grid",
            title="Export restricted",
            notes="",
            starts_at=start,
            ends_at=end,
            effect=effect,
            stations_out=list(stations_out),
            available_dc_mw=panels_mw,
        )

    def cancel(self, incident: PlantIncident, at: datetime) -> None:
        self.at(at)
        finish_incident(
            WorkspaceMember(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            incident_id=incident.pk,
            expected_revision=incident.revision,
            cancel=True,
        )

    def capacity(self, rows: tuple[Row, ...], at: datetime) -> int:
        return enrol_capacity(self.plant, self.system.admin, at, rows).revision

    def arguments(self, first: date, last: date, *options: str) -> list[str]:
        return [
            "--username",
            self.system.admin.username,
            "--plant-id",
            str(self.plant.pk),
            "--from",
            first.isoformat(),
            "--to",
            last.isoformat(),
            *options,
        ]

    def replay(self, first: date, last: date, *options: str) -> tuple[str, CommandError | None]:
        out = StringIO()
        try:
            call_command(
                "replay_forecast_method", *self.arguments(first, last, *options), stdout=out
            )
        except CommandError as error:
            return out.getvalue(), error
        return out.getvalue(), None

    def replay_json(self, first: date, last: date, *options: str) -> dict[str, Any]:
        text, error = self.replay(first, last, *options, "--json")
        assert error is None, error
        return dict(json.loads(text))


def rewrite(row: MethodIssue, **changes: object) -> MethodIssue:
    """Issues are immutable rows; a test replaces one to model a damaged or late record."""
    clone = copy(row)
    for name, value in changes.items():
        setattr(clone, name, value)
    with transaction.atomic():
        MethodIssue.objects.filter(pk=clone.pk).delete()
        clone.save(force_insert=True)
    return clone


def without(inputs: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: value for key, value in inputs.items() if key not in keys}


@contextmanager
def without_reconcile_time_budget(seconds: float = 300.0) -> Iterator[None]:
    """Hold the reconcile wall-clock limits out so tests depend on paging, not runner speed.

    PostgreSQL's own vacuum can lock a table for a few milliseconds at any moment; the reconcile
    then leaves the plant for its next cycle, which a test that runs one cycle never reaches.
    """
    from pyracast.method_forecasts import forecast_update_reconcile as reconcile_mod

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(reconcile_mod, "RECONCILE_SECONDS", seconds)
        mp.setattr(reconcile_mod, "RECONCILE_LOCK_MILLISECONDS", 10_000)
        mp.setattr(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: 0.0))
        yield


def issued_late(row: MethodIssue) -> MethodIssue:
    return rewrite(row, issued_at=day_ahead_decision_cutoff(row.target_date) + timedelta(minutes=1))


def day_of(document: dict[str, Any], day: date) -> dict[str, Any]:
    return next(entry for entry in document["days"] if entry["day"] == day.isoformat())


def call_for(calls: list[MethodInput], target_days: tuple[date, ...]) -> list[MethodInput]:
    return [call for call in calls if call.target_days == target_days]


def history_hours(inputs: MethodInput, day: date) -> set[datetime]:
    start, end = local_day_bounds(day, inputs.plant.timezone)
    return {hour.start for hour in inputs.meter if start <= hour.start < end}


def replay_plant(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, *, label: str = ""
) -> ReplayPlant:
    system, plant = neutral_plant(monkeypatch, label=label)
    facts = enroll(system, plant, monkeypatch, rows=FACTS)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = meter_source(plant, system.member, name="Meter")
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    return ReplayPlant(system, plant, facts, configuration, connection, monkeypatch)


def fixed_history(first: date, days: int) -> None:
    seed_hosted_runs(
        HostedRun(
            model=member.value,
            kind="fixed_24h",
            first_hour=datetime.combine(first + offset * DAY, time.min, UTC),
            hour_count=24,
            latitude=39,
            longitude=35,
            mode="paid",
            cell_latitude=39,
            cell_longitude=35,
            elevation_m=1000,
            ghi=[400.0] * 24,
            dni=[500.0] * 24,
            dhi=[100.0] * 24,
            temperature_2m=[15.0] * 24,
            wind_speed_10m=[2.0] * 24,
            request={},
            fetched_at=datetime.combine(first + offset * DAY, time.min, UTC) + 2 * DAY,
            sha256=f"{offset:064x}",
        )
        for offset in range(days)
        for member in Member
    )


def replay_json(
    username: str, plant_id: int, first_day: str, last_day: str, *extra: str
) -> dict[str, Any]:
    out = StringIO()
    call_command(
        "replay_forecast_method",
        "--username",
        username,
        "--plant-id",
        str(plant_id),
        "--from",
        first_day,
        "--to",
        last_day,
        *extra,
        "--json",
        stdout=out,
    )
    return cast(dict[str, Any], json.loads(out.getvalue()))
