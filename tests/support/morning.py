from collections.abc import Callable, Container
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import LazySettings
from django.db.models import QuerySet
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DayStatus, Member
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.access_probe import deliver_access_probe
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.operations import configure_reminders
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration import dispatcher
from pyracast.orchestration import reconcile as reconciliation
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import (
    FORECAST_UPDATE_FORWARD,
    METHOD_ISSUE,
    MORNING_WEATHER,
    WEATHER_ACCESS,
    register_actors,
)
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts, ProductionObservation
from pyracast.update_clock import catch_up_checks, window_checks
from tests.support.domain import System
from tests.support.hosted_weather import POINT, horizontal_light, recorded_history
from tests.support.method_issues import (
    accept_any_record,
    enroll,
    fake_version,
    for_days,
    neutral_plant,
    present_version,
    recorded_access,
    sample_stages,
    weather_transport,
)
from tests.support.notifications import LOCAL_MAIL, member_set
from tests.support.prepared_rows import prepared

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
TICK = timedelta(seconds=5)
REFERENCE = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
WINDOW = window_checks(REFERENCE)
CATCH_UP = catch_up_checks(REFERENCE)
TODAY, TOMORROW, AFTER = (REFERENCE.date() + n * DAY for n in range(3))
DAYS = (TODAY, TOMORROW, AFTER)
ICON = Member.ICON_GLOBAL
GFS = Member.GFS
GATE_ICON = gate_run(ICON, REFERENCE)


def weather(request: httpx.Request, *, missing: int | None = None) -> httpx.Response:
    data = recorded_history(request).json()
    hourly = data["hourly"]
    ghi = hourly["shortwave_radiation"]
    for index, value in enumerate(ghi):
        if value is None:
            start = datetime.fromisoformat(hourly["time"][index]) - HOUR
            available = horizontal_light(start.date(), data["latitude"], data["longitude"])
            ghi[index] = round(float(available[start.hour]) / 3, 2)
            if hourly["diffuse_radiation"][index] is None:
                hourly["diffuse_radiation"][index] = ghi[index]
    for field_name, hours in hourly.items():
        if field_name != "time":
            valid = next(value for value in hours if value is not None)
            hourly[field_name] = [valid if value is None else value for value in hours]
    if missing is not None:
        hourly["direct_normal_irradiance"][missing] = None
    return httpx.Response(200, json=data)


def _nothing(*_: object, **__: object) -> int:
    return 0


def collect_point(now: datetime, check: datetime) -> None:
    schedule_morning_opportunities(now)
    deliver_morning_opportunity(MorningOpportunity.objects.get(check_at=check).pk)


def hold_run(
    member: Member,
    run: datetime,
    fetched: datetime,
    *,
    version: int = 1,
    missing: int | None = None,
) -> int:
    model = Model(member.value)
    window = HourWindow(run, run + 3 * DAY)
    series = fetch_run(
        configured_access(),
        model,
        POINT,
        run,
        window,
        now=lambda: fetched,
        transport=httpx.MockTransport(lambda request: weather(request, missing=missing)),
    )
    assert (
        store_series(
            HistoryItem(model, "single_run", run, window),
            series,
            POINT,
            version=version,
            clock=lambda: fetched,
        )
        == "stored"
    )
    from pyracast.hosted_weather.models import HostedRun

    return HostedRun.objects.get(model=model, run_time=run, version=version).pk


def is_gate(request: httpx.Request, member: Member) -> bool:
    params = request.url.params
    return params["models"] == member.value and datetime.fromisoformat(params["run"]).replace(
        tzinfo=UTC
    ) == gate_run(member, REFERENCE)


def is_previous(request: httpx.Request) -> bool:
    params = request.url.params
    return params["models"] == ICON and params["run"] == "2026-12-02T18:00"


@dataclass
class Morning:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    monkeypatch: pytest.MonkeyPatch
    now: datetime = REFERENCE
    access_probes: bool = False
    background_planned: bool = False
    received: list[httpx.Request] = field(default_factory=list, repr=False)

    def transport(self, answer: Callable[[httpx.Request], httpx.Response] = weather) -> None:
        self.received = weather_transport(self.monkeypatch, answer)

    def hold_previous(self) -> None:
        for member in Member:
            for offset in (1, 2, 3):
                slot = REFERENCE - offset * DAY
                hold_run(member, gate_run(member, slot), slot)

    def cycle(
        self, at: datetime, *, deliver: bool = True, leave_out: Container[str] = ()
    ) -> dict[str, list[int]]:
        """Without a market connection the metering phase, a third of a cycle, finds nothing.

        The work of the background queue is planned in the first cycle only, because no cycle that
        delivers carries it out.
        """
        with self.monkeypatch.context() as patch:
            if deliver and self.background_planned:
                patch.setattr(dispatcher, "dispatch_background", _nothing)
                patch.setattr(reconciliation, "reconcile_weather_feeds", _nothing)
                patch.setattr(reconciliation, "reconcile_retrospective", _nothing)
            self.background_planned = True
            return self._cycle(at, deliver=deliver, leave_out=leave_out)

    def _cycle(
        self, at: datetime, *, deliver: bool, leave_out: Container[str]
    ) -> dict[str, list[int]]:
        self.now = at
        broker = StubBroker()
        actors = register_actors(broker)
        market = EpiasConnection.objects.exists()
        for name, operation in phases(actors, at):
            if name in leave_out or (name == "metering" and not market):
                continue
            assert not operation().error
        messages = {
            name: [Message.decode(queue.get_nowait()) for _ in range(queue.qsize())]
            for name, queue in broker.queues.items()
        }
        if deliver:
            deliveries: dict[str, Callable[[int], object]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                FORECAST_UPDATE_FORWARD.actor: deliver_forecast_update,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
                WEATHER_ACCESS.actor: deliver_access_probe
                if self.access_probes
                else lambda _service_id: None,
            }
            for message in messages[METHOD_ISSUE.queue]:
                deliveries[message.actor_name](message.args[0])
        broker.close()
        return {name: [m.args[0] for m in queue] for name, queue in messages.items()}

    def rows(self) -> QuerySet[MethodIssue]:
        return MethodIssue.objects.filter(plant=self.plant).order_by("issued_at", "target_date")

    def job(self) -> MethodSlotJob:
        return MethodSlotJob.objects.get(plant=self.plant, slot_at=REFERENCE)

    def checks(self) -> QuerySet[Any]:
        return (
            apps.get_model("method_forecasts", "MethodCheck")
            .objects.filter(job=self.job())
            .order_by("check_at")
        )

    def meter_day(self, day: date, energy_mwh: float = 12.0) -> datetime:
        configuration = self.plant.current_configuration
        assert configuration is not None
        start, end = local_day_bounds(day, self.system.region.timezone)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=self.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=start + offset * HOUR,
                ends_at=start + (offset + 1) * HOUR,
                energy_mwh=energy_mwh,
                source="Plant meter",
                recorded_by=self.system.member,
            )
            for offset in range((end - start) // HOUR)
        )
        return start

    def outage(
        self, start: datetime, end: datetime | None, *, panels_mw: float | None = None
    ) -> PlantIncident:
        return save_incident(
            WorkspaceMember(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            kind="grid",
            title="Grid stopped",
            notes="",
            starts_at=start,
            ends_at=end,
            effect="plant_stopped" if panels_mw is None else "reduced_capacity",
            stations_out=[],
            available_dc_mw=panels_mw,
        )


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    stored = prepared("a mailed plant", lambda: _mailed_plant(monkeypatch))
    return _scenario(monkeypatch, settings, *stored)


def _mailed_plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - 4 * DAY)
    system.member.email = "forecast@example.com"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    configure_reminders(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["forecast@example.com"],
        now=REFERENCE - 4 * DAY,
    )
    return system, plant, facts


def build_morning(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    return _scenario(monkeypatch, settings, *_mailed_plant(monkeypatch))


def _scenario(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    system: System,
    plant: Plant,
    facts: PlantMethodFacts,
) -> Morning:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    scenario = Morning(system, plant, facts, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: scenario.now)
    clock = SimpleNamespace(now=lambda _: scenario.now)
    monkeypatch.setattr("pyracast.notifications.runtime.datetime", clock)
    accept_any_record(monkeypatch)
    present_version(monkeypatch)
    scenario.transport()
    return scenario


make_morning = build_morning


def morning_version(scenario: Morning, *, before_return: Callable[[], None] | None = None) -> None:
    from pyracast.forecast_method.contract import MethodOutput

    fake_version(scenario.monkeypatch, before_return=before_return)
    fake = issue.forecast

    def forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        from dataclasses import replace

        output = fake(calculation, prepared, asked)
        days = []
        for day in output.days:
            used = tuple(run.member for run in inputs.runs if run.day == day.day)
            status: DayStatus = "issued" if len(used) >= 2 else "too_few_members"
            days.append(
                replace(
                    day,
                    members_used=used,
                    status=status,
                    hours=day.hours if status == "issued" else (),
                    stages=day.stages if status == "issued" else sample_stages(0),
                )
            )
        return replace(output, days=tuple(days))

    scenario.monkeypatch.setattr(issue, "forecast", forecast)


def forecast_payloads(row: MethodIssue) -> dict[str, Any]:
    assert row.payloads is not None
    return {
        resolution: {
            **payload,
            "provenance": {
                key: value
                for key, value in payload["provenance"].items()
                if key not in ("slot_at", "issued_at")
            },
        }
        for resolution, payload in row.payloads.items()
    }
