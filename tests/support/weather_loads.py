from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import reduce
from http.cookies import SimpleCookie
from importlib import import_module, util
from operator import or_
from typing import Any, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.apps import apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection, models, transaction
from django.db.models import Q
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.epias import EpiasPlant
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    HostedRunRecheck,
    WeatherFeed,
    WeatherPointSpend,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering.market_calendar import HORIZON_DAYS
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.metering.plant_codes import propose_code
from pyracast.method_forecasts import (
    background_admission,
    operator,
    readiness,
    weather_feeds,
    weather_history_delivery,
    weather_history_eligibility,
    weather_history_reconcile,
)
from pyracast.method_forecasts.weather_feeds import active_feeds, ensure_weather_feed, point_fields
from pyracast.openmeteo import fetch
from pyracast.openmeteo.client import OpenMeteoError, open_client
from pyracast.openmeteo.public_store.child import HeldSteps
from pyracast.openmeteo.series import VARIABLES, HourWindow, Model, Point
from pyracast.orchestration import background
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.hosted_weather import refuse_socket, seed_hosted_runs
from tests.support.meter_periods import collected
from tests.support.metering import FixtureClient, connect, shorten_meter_history
from tests.support.method_issues import recorded_access
from tests.support.openmeteo import body
from tests.support.prepared_rows import prepared
from tests.support.production_files import enter_observations

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)
# All six named runs are available to the background buyer after the morning checks.
AS_OF = datetime(2026, 12, 10, 10, 0, 5, tzinfo=UTC)
TODAY = AS_OF.date()
DECLARED_START = date(2025, 1, 1)
ANNUAL_FLOOR = date(2025, 12, 10)
JUNE = date(2026, 6, 1)
ENTRY_START = TODAY - 42 * DAY
ZONE = ZoneInfo("Europe/Istanbul")
WEATHER_ACTOR = "deliver_weather_feed"
MIDNIGHT_MODELS = (
    Model.ICON_GLOBAL,
    Model.ECMWF_IFS025,
    Model.ECMWF_AIFS025_SINGLE,
    Model.GFS_GLOBAL,
)
EVENING_MODELS = (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)


@dataclass(frozen=True)
class WeatherKey:
    model: Model
    first_hour: datetime
    kind: str = "single_run"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, UTC)


GATE_DAY = midnight(TODAY)
REFUSED_RUN = {"error": True, "reason": "No archived run for this initialization"}
RECHECK_INTERVAL = 30 * DAY


class InterruptedDeliveryError(BaseException):
    pass


def request_key(request: httpx.Request) -> WeatherKey:
    params = request.url.params
    model = Model(params["models"])
    if "run" in params:
        return WeatherKey(model, datetime.fromisoformat(params["run"]).replace(tzinfo=UTC))
    start = datetime.fromisoformat(params["start_hour"]).replace(tzinfo=UTC) - HOUR
    lead = params["hourly"].split(",")[0][-1]
    return WeatherKey(model, start, f"fixed_{int(lead) * 24}h")


def complete_horizon(first: date, final: date = TODAY) -> set[WeatherKey]:
    named = {
        WeatherKey(model, midnight(day) + hour * HOUR)
        for offset in range((final - max(first - 2 * DAY, date(2026, 4, 2))).days + 1)
        for day in (max(first - 2 * DAY, date(2026, 4, 2)) + offset * DAY,)
        for hour, inventory in ((0, MIDNIGHT_MODELS), (18, EVENING_MODELS))
        if hour == 0 or day < final
        for model in inventory
    }
    fixed = {
        WeatherKey(model, midnight(first - DAY + offset * DAY), "fixed_24h")
        for offset in range((date(2026, 4, 4) - (first - DAY)).days + 1)
        for model in MIDNIGHT_MODELS
    }
    return named | fixed


def weather_answer(request: httpx.Request, *, empty: bool = False) -> httpx.Response:
    params = request.url.params
    if "run" in params:
        first = datetime.fromisoformat(params["run"])
        hours = int(params["forecast_hours"])
    else:
        first = datetime.fromisoformat(params["start_hour"])
        hours = (datetime.fromisoformat(params["end_hour"]) - first) // HOUR + 1
    names = params["hourly"].split(",")
    return httpx.Response(
        200,
        json={
            "latitude": float(params["latitude"]),
            "longitude": float(params["longitude"]),
            "elevation": 1000,
            "utc_offset_seconds": 0,
            "hourly_units": {
                "time": "iso8601",
                **{
                    name: "undefined" if empty else variable.unit
                    for name, variable in zip(names, VARIABLES, strict=True)
                },
            },
            "hourly": {
                "time": [(first + i * HOUR).isoformat(timespec="minutes") for i in range(hours)],
                **{name: [None if empty else 15.0] * hours for name in names},
            },
        },
    )


def stored_payload(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
    """What the public store holds of a run, with the figures of `weather_answer`."""
    window = HourWindow(run, run + (hours - 1) * HOUR)
    _, params = fetch.weather_parameters(model, point, window, suffix="", run=run)
    request = httpx.Request("GET", "https://store.invalid/v1/forecast", params=params)
    payload: dict[str, object] = weather_answer(request).json()
    return payload


def read_by_one_reader(
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[Model, Point, datetime, int], dict[str, object]] = stored_payload,
    *,
    held: dict[tuple[Model, datetime], HeldSteps] | None = None,
) -> list[list[tuple[Model, datetime]]]:
    """The public store as `read` answers for each run; the runs that each reader was given.
    Those that came with their own steps are added to `held`."""
    readers: list[list[tuple[Model, datetime]]] = []

    def read_many(
        point: Point,
        runs: Sequence[tuple[Model, datetime]],
        hours: int,
        _seconds: float,
        steps: Mapping[tuple[Model, datetime], HeldSteps],
    ) -> list[dict[str, object]]:
        readers.append(list(runs))
        if held is not None:
            held.update(steps)
        answers: list[dict[str, object]] = []
        for model, run in runs:
            try:
                answers.append(read(model, point, run, hours))
            except OpenMeteoError as error:
                answers.append(
                    {
                        "failure": error.code,
                        "status_code": error.status_code,
                        "retry_after_seconds": error.retry_after_seconds,
                    }
                )
        return answers

    monkeypatch.setattr(fetch, "read_many_runs_apart", read_many)
    return readers


def verified_absence(request: httpx.Request) -> httpx.Response:
    key = request_key(request)
    recorded = body(f"run-unavailable-{key.model}")
    stamp = key.first_hour.strftime("%Y-%m-%dT%H:%MZ").encode()
    return httpx.Response(400, content=recorded.replace(b"2020-01-01T00:00Z", stamp))


def missing_weather(request: httpx.Request) -> httpx.Response:
    return (
        verified_absence(request)
        if "run" in request.url.params
        else weather_answer(request, empty=True)
    )


def store_answer(request: httpx.Request, at: datetime) -> None:
    from pyracast.hosted_weather.fetching import fetch_history_item
    from pyracast.hosted_weather.plan import HistoryItem, Kind
    from pyracast.hosted_weather.store import store_series
    from pyracast.openmeteo.access import configured_access

    key = request_key(request)
    named = key.kind == "single_run"
    window = HourWindow(key.first_hour, key.first_hour + (3 if named else 1) * DAY)
    item = HistoryItem(key.model, cast(Kind, key.kind), key.first_hour if named else None, window)
    point = Point(float(request.url.params["latitude"]), float(request.url.params["longitude"]))
    series = fetch_history_item(
        item,
        configured_access(),
        point,
        now=lambda: at,
        transport=httpx.MockTransport(weather_answer),
    )
    assert store_series(item, series, point, clock=lambda: at) == "stored"


def addressed_to(plant: Plant, request: httpx.Request) -> bool:
    return float(request.url.params["longitude"]) == plant.region.longitude


def history_rows(name: str) -> models.QuerySet[Any]:
    app = apps.get_app_config("hosted_weather")
    models_by_name = {model.__name__: model for model in app.get_models()}
    assert name in models_by_name, f"Background weather history must persist {name}."
    return models_by_name[name]._default_manager.all()


def seed_held(
    plant: Plant,
    keys: Iterable[WeatherKey],
    *,
    fetched_at: datetime = AS_OF,
    mode: str = "paid",
    missing_hour: int | None = None,
) -> None:
    rows = []
    for key in keys:
        named = key.kind == "single_run"
        count = 72 if named else 24
        values = [15.0] * count
        dni: list[float | None] = list(values)
        if missing_hour is not None:
            dni[missing_hour] = None
        rows.append(
            HostedRun(
                model=key.model,
                kind=key.kind,
                run_time=key.first_hour if named else None,
                first_hour=key.first_hour,
                hour_count=count,
                latitude=plant.region.latitude,
                longitude=plant.region.longitude,
                mode=mode,
                cell_latitude=plant.region.latitude,
                cell_longitude=plant.region.longitude,
                elevation_m=1000,
                ghi=values,
                dni=dni,
                dhi=values,
                temperature_2m=values,
                wind_speed_10m=values,
                request={},
                fetched_at=fetched_at,
                sha256="0" * 64,
            )
        )
    seed_hosted_runs(rows)


class WeatherPlantMeter(FixtureClient):
    def __init__(self, plant: Plant, *, settlement: bool) -> None:
        super().__init__()
        self.identity = EpiasPlant(plant.pk, f"40X{plant.pk:013d}", plant.name, plant.name)
        self.settlement = settlement

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return (self.identity,)

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        return self.identity if self.settlement else None


@dataclass
class Clock:
    now: datetime = AS_OF
    seconds: float = 0.0

    def advance(self, duration: timedelta) -> None:
        self.now += duration
        self.seconds += duration.total_seconds()

    def sleep(self, seconds: float) -> None:
        self.advance(seconds * SECOND)

    def monotonic(self) -> float:
        return self.seconds


@dataclass
class WeatherScenario:
    clock: Clock
    admin: User
    client: Client
    broker: StubBroker
    actors: dict[str, Actor[[int], None]]
    monkeypatch: pytest.MonkeyPatch
    requests: list[tuple[datetime, httpx.Request]] = field(default_factory=list)
    answer: Callable[[httpx.Request], httpx.Response] = weather_answer

    def transport(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((self.clock.now, request))
        return self.answer(request)

    def plant(
        self,
        name: str = "Tracking plant",
        *,
        latitude: float = 39,
        longitude: float = 35,
        first: date = DECLARED_START,
        production_start: date = DECLARED_START,
        approved: bool = True,
        mounting: str = "tracking",
        eic: str = "",
    ) -> Plant:
        tenant = Tenant.objects.create(name=name)
        user = User.objects.create(username=f"workspace-{tenant.pk}")
        Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
        access = Member(user)
        region = submit_region(access, tenant.pk, name=name, latitude=latitude, longitude=longitude)
        plant = create_plant(
            access,
            tenant.pk,
            region.pk,
            PlantParameters(name=name, production_start=production_start),
            Values(100, 130, first, mounting_type=mounting),
        )
        if eic:
            propose_code(access, tenant.pk, region.pk, plant.pk, code=eic, from_creation=True)
        if approved:
            approve_region(self.admin, region.pk, self.clock.now, verified_market_code=False)
            plant.refresh_from_db()
        return plant

    def connect(
        self, plant: Plant, *, settlement: bool = True, measured: bool = True
    ) -> EpiasConnection:
        """`measured` stores the initial batch as collected; otherwise it stays pending."""
        provider = WeatherPlantMeter(plant, settlement=settlement)
        link = connect(plant, self.admin, provider, identity=provider.identity)
        if measured:
            from pyracast.metering.models import MeterRequirement
            from tests.support.job_states import seed_completed_meter_history

            collected(EpiasCollectionJob.objects.filter(connection=link), self.clock.now)
            remaining = list(
                MeterRequirement.objects.filter(
                    period__collection__metersubscription__connection=link, status="pending"
                )
            )
            if remaining:
                seed_completed_meter_history(remaining, now=self.clock.now)
        return link

    def phase(self, phase: str) -> None:
        operations = dict(phases(self.actors, self.clock.now))
        assert phase in operations, f"The dispatcher must run its {phase} phase."
        assert not operations[phase]().error

    def reconcile(self) -> None:
        """A planning cycle in which the search for earlier weather days is due."""
        self.monkeypatch.setattr(weather_history_reconcile._earlier_days_searches, "_until", {})
        self.phase("reconcile")

    def messages(self, queue: str = "retrospective") -> list[Message[None]]:
        queued = self.broker.queues[queue]
        return [Message.decode(queued.get_nowait()) for _ in range(queued.qsize())]

    def publish(self) -> list[Message[None]]:
        self.phase("background")
        return self.messages()

    def publish_weather(self) -> list[Message[None]]:
        """Leaves out the past days that a plant with whole weather and enough production gets."""
        return [message for message in self.publish() if message.actor_name == WEATHER_ACTOR]

    def deliver(self, identifier: int) -> None:
        assert WEATHER_ACTOR in self.actors, "Register the weather history delivery actor."
        actor = cast("Actor[..., None]", self.actors[WEATHER_ACTOR])
        actor(identifier, monotonic=self.clock.monotonic, sleep=self.clock.sleep)

    def slice(self, identifier: int) -> None:
        messages = self.publish_weather()
        assert [(message.actor_name, tuple(message.args)) for message in messages] == [
            (WEATHER_ACTOR, (identifier,))
        ]
        assert messages[0].kwargs == {}
        self.deliver(identifier)

    def feeds(self, plant: Plant) -> models.QuerySet[WeatherFeed]:
        return active_feeds().filter(
            latitude=coordinate_decimal(plant.region.latitude),
            longitude=coordinate_decimal(plant.region.longitude),
        )

    def page(self, plant: Plant, language: str = "en") -> str:
        response = self.client.get(
            reverse("admin:workspace_plant", args=(plant.region_id,)),
            headers={"Accept-Language": language},
        )
        assert response.status_code == 200
        return response.content.decode()

    def places(self, count: int) -> None:
        """Points at work side by side; one keeps the order of the deliveries plain."""
        self.monkeypatch.setattr(background_admission, "WEATHER_POINTS", count)

    def limits(self, load: int, month: int) -> None:
        assert (
            history_rows("WeatherHistorySettings").update(
                calls_per_point_entry=load,
                calls_per_point_repair_month=min(500, month),
                calls_per_month=month,
            )
            == 1
        )


def charged(feed: WeatherFeed) -> int:
    return WeatherPointSpend.objects.get(**point_fields(feed)).entry_calls


@transaction.atomic
def weather_feed(
    plant: Plant, status: str = "active", *, calls: int = 0, **state: Any
) -> WeatherFeed:
    region = plant.region
    feed = ensure_weather_feed(region.latitude, region.longitude, region.timezone, timezone.now())
    WeatherPointSpend.objects.filter(**point_fields(feed)).update(entry_calls=calls)
    if status == "stopped":
        state.update(
            stop_generation=feed.stop_generation + 1,
            stopped_at=timezone.now(),
            next_work_at=None,
            next_work_tier=None,
        )
        state.setdefault("stop_reason", "provider_unavailable")
    if state.get("entry_complete_at"):
        state["entry_remaining_items"] = 0
    if state.get("pending_attempt_token"):
        state.setdefault("pending_attempt_bucket", "entry")
    active_feeds().filter(pk=feed.pk).update(status=status, **state)
    feed.refresh_from_db()
    return feed


def shorten_history(weather: WeatherScenario, first: date = ENTRY_START) -> None:
    """New points buy weather and new meters ask for readings from `first` on, not for a year."""
    window = weather.clock.now.date() - first
    if window < HORIZON_DAYS * DAY:
        shorten_meter_history(weather.monkeypatch, days=window.days)
    weather.monkeypatch.setattr(readiness, "earliest_learning_start", lambda: first)
    weather.monkeypatch.setattr(operator, "learning_start", lambda: first)
    for module in (weather_feeds, weather_history_eligibility, operator):
        weather.monkeypatch.setattr(module, "back_to_learning", lambda day: day)
    for module in (weather_feeds, weather_history_eligibility, readiness, operator):
        weather.monkeypatch.setattr(module, "ANNUAL_WINDOW", window)


def _drop_held(keys: Collection[WeatherKey]) -> None:
    wanted = (Q(model=k.model, kind=k.kind, first_hour=k.first_hour) for k in keys)
    dropped = list(
        HostedRun.objects.filter(reduce(or_, wanted, Q(pk=None))).values_list("pk", flat=True)
    )
    with transaction.atomic(), connection.cursor() as cursor:
        # Stored weather is never deleted by the product, so its triggers refuse this.
        cursor.execute("SET LOCAL session_replication_role = replica")
        for model in (HostedRunAvailability, HostedRunEvidence):
            model.objects.filter(run__in=dropped).delete()
        HostedRun.objects.filter(pk__in=dropped).delete()


def held_plant(
    weather: WeatherScenario,
    missing: Collection[WeatherKey],
    *,
    first: date,
    opened: date,
    measured: bool = True,
) -> Plant:
    """The first plant of a test with all weather since `opened` but the missing keys."""
    shorten_history(weather, opened)
    now = weather.clock.now

    def build() -> tuple[User, SimpleCookie, Plant]:
        plant = weather.plant(first=first)
        weather.connect(plant, measured=measured)
        seed_held(plant, complete_horizon(opened, now.date()), fetched_at=now)
        return weather.admin, weather.client.cookies, plant

    weather.admin, weather.client.cookies, plant = prepared(
        f"weather held for {first} from {opened} at {now}, measured {measured}", build
    )
    _drop_held(missing)
    return plant


def missing_keys(
    weather: WeatherScenario, keys: set[WeatherKey], *, first: date = ENTRY_START
) -> Plant:
    return held_plant(weather, keys, first=first, opened=first)


def new_load(weather: WeatherScenario, plant: Plant) -> WeatherFeed:
    weather.reconcile()
    return weather.feeds(plant).get()


def quote_history(plant: Plant, now: datetime) -> Any:
    name = "pyracast.method_forecasts.weather_history_planning"
    assert util.find_spec(name) is not None, "Expose the database-only weather history quote."
    return import_module(name).quote_weather_history(plant, now)


def quote_has(quote: Any, key: WeatherKey) -> bool:
    return any(
        (item.model, item.kind, item.window.start) == (key.model, key.kind, key.first_hour)
        for item in quote.keys
    )


def plant_member(plant: Plant) -> Member:
    return Member(Membership.objects.get(tenant_id=plant.region.tenant_id).user)


def record_day(plant: Plant, day: date, *, quality: str = "valid") -> list[int]:
    first = datetime.combine(day, datetime.min.time(), ZONE).astimezone(UTC)
    assert plant.current_configuration_id is not None
    result = enter_observations(
        plant_member(plant),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[
            ObservationInput(first + hour * HOUR, first + (hour + 1) * HOUR, Decimal(1), quality)
            for hour in range(24)
        ],
    )
    assert result["count"] == 24
    return result["ids"]


def seed_facts(weather: WeatherScenario, plant: Plant, first: date) -> None:
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        altitude_m=1000,
        recorded_at=weather.clock.now,
        history_from=first,
        actor=weather.admin,
        reason="Dated facts at the approved point",
    )


def plant_without_weather(
    weather: WeatherScenario,
    *,
    name: str = "Plant without weather",
    longitude: float = 35,
    measured: bool = True,
    history_from: date | None = ENTRY_START,
) -> Plant:
    if history_from is not None:
        shorten_history(weather, history_from)
    plant = weather.plant(name, longitude=longitude)
    weather.connect(plant, measured=measured)
    return plant


def dispatch_slice(weather: WeatherScenario) -> int:
    (message,) = weather.publish()
    assert message.actor_name == "deliver_weather_feed"
    (identifier,) = message.args
    weather.deliver(identifier)
    return int(identifier)


def observe_missing_run(
    plant: Plant, key: WeatherKey, recorded_at: datetime, *, mode: str = "paid"
) -> None:
    HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256(mode, key.model, key.kind),
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        mode=mode,
        model=key.model,
        kind=key.kind,
        first_hour=key.first_hour,
        recorded_at=recorded_at,
        cause="mature_confirmed_absence",
        due_at=recorded_at + RECHECK_INTERVAL,
    )


def incident_pair(weather: WeatherScenario) -> tuple[Plant, list[WeatherKey]]:
    hours = (midnight(date(2026, 6, 11)), midnight(date(2026, 6, 10)) + 18 * HOUR)
    missing = [WeatherKey(Model.ECMWF_AIFS025_SINGLE, hour) for hour in hours]
    observed = {WeatherKey(Model.ECMWF_IFS025, hour) for hour in hours}
    plant = missing_keys(weather, set(missing) | observed, first=JUNE)
    for key in observed:
        observe_missing_run(plant, key, weather.clock.now - 10 * DAY)
    return plant, missing


@pytest.fixture
def weather(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Iterable[WeatherScenario]:
    clock = Clock()
    monkeypatch.setattr(timezone, "now", lambda: clock.now)
    recorded_access(monkeypatch, settings)
    client, admin = verified_admin()
    broker = StubBroker()
    scenario = WeatherScenario(clock, admin, client, broker, register_actors(broker), monkeypatch)
    scenario.places(1)
    # A turn's end publishes nothing by itself; a test sees what the dispatcher publishes.
    monkeypatch.setattr(background, "publish_next_weather", lambda: 0)
    # A shorter turn ends within what a test asks for.
    monkeypatch.setattr(weather_history_delivery, "SLICE_CALLS", 20)
    for model in apps.get_app_config("hosted_weather").get_models():
        if model.__name__ == "WeatherHistorySettings":
            model._default_manager.get_or_create()
    monkeypatch.setattr(
        fetch,
        "open_client",
        lambda transport, **hooks: open_client(
            transport or httpx.MockTransport(scenario.transport), **hooks
        ),
    )
    for module in ("acquisition", "market_directory", "official_schedules"):
        monkeypatch.setattr(f"pyracast.metering.{module}.get_epias_client", refuse_socket)
    try:
        yield scenario
    finally:
        broker.close()
