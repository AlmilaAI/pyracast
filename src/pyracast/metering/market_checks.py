"""Read-only market checks for the host: provider answers are counted and compared, never shown."""

import re
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from time import monotonic, sleep

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.utils import timezone

from pyracast.accounts.authorization import is_platform_admin
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.epias import (
    READ_KEYS,
    SCHEDULE_ORG_BATCH,
    TIMEZONE,
    AnswerObserver,
    EpiasCall,
    EpiasClient,
    EpiasError,
    EpiasPlant,
    OfficialKgupDay,
    response_changed,
)
from pyracast.metering.client import build_epias_client
from pyracast.metering.market_admission import manual_request
from pyracast.metering.market_priority import leading
from pyracast.metering.meter_periods import meter_period_jobs
from pyracast.metering.models import (
    EpiasConnection,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
)
from pyracast.metering.official_schedules import (
    current_schedule_mapping,
    mapping_units,
    plan_hour_totals,
    read_official_schedule,
)
from pyracast.metering.plausibility import refuse_implausible_energy
from pyracast.metering.scheduler import provider_plant
from pyracast.plants.models import Plant

WAIT_LIMIT_SECONDS = 600
BUSY = "market account busy"
RESCALE_FACTOR = 10
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
Hours = dict[datetime, Decimal]


class MarketBusyError(Exception):
    pass


def observed_epias_client(observer: AnswerObserver) -> EpiasClient:
    return build_epias_client(observer)


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


JSON_TYPES = ("null", "boolean", "number", "string", "array", "object")


@dataclass
class Shape:
    """Counts of an answer's rows by key and JSON type; no value or unknown key name is kept."""

    call: EpiasCall
    rows: int = 0
    types: dict[str, Counter[str]] = field(default_factory=dict)
    absent: Counter[str] = field(default_factory=Counter)
    unknown_rows: int = 0

    def add(self, payload: object) -> None:
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return
        known = READ_KEYS[self.call]
        for item in items:
            self.rows += 1
            if not isinstance(item, dict):
                self.unknown_rows += 1
                continue
            for key in known:
                if key in item:
                    self.types.setdefault(key, Counter())[_json_type(item[key])] += 1
                else:
                    self.absent[key] += 1
            if not item.keys() <= set(known):
                self.unknown_rows += 1

    def key_segments(self) -> list[str]:
        if not self.rows:
            return []
        segments = []
        for key in READ_KEYS[self.call]:
            counts = self.types.get(key, Counter())
            parts = [f"{kind} {counts[kind]}" for kind in JSON_TYPES if counts[kind]]
            if self.absent[key]:
                parts.append(f"absent in {self.absent[key]} of {self.rows} rows")
            segments.append(f"{key}: {', '.join(parts)}")
        return [*segments, f"unknown keys in {self.unknown_rows} rows"]


class AnswerRecorder:
    """Counts only what arrives while a check's own read is under way."""

    def __init__(self) -> None:
        self._shapes: dict[EpiasCall, Shape] | None = None
        self.signed_in_during_read = False

    def signed_in(self) -> None:
        if self._shapes is not None:
            self.signed_in_during_read = True

    def answered(self, call: EpiasCall, payload: object) -> None:
        if self._shapes is not None:
            self._shapes.setdefault(call, Shape(call)).add(payload)

    @contextmanager
    def read(self) -> Iterator[dict[EpiasCall, Shape]]:
        shapes: dict[EpiasCall, Shape] = {}
        self._shapes = shapes
        try:
            yield shapes
        finally:
            self._shapes = None


@dataclass
class Line:
    label: str
    outcome: str
    shape: Shape | None = None
    hours: tuple[int, int] | None = None

    @property
    def passed(self) -> bool:
        return self.outcome in ("matches", "unpublished") or self.outcome.startswith(
            "not exercised"
        )

    def text(self) -> str:
        parts = [self.outcome]
        if self.shape is not None:
            parts.append(f"rows {self.shape.rows}")
        if self.hours is not None:
            parts.append(f"hours compared {self.hours[0]}, differing {self.hours[1]}")
        if self.shape is not None:
            parts.extend(self.shape.key_segments())
        return f"{self.label}: {' | '.join(parts)}"


def outcome_of(error: Exception) -> str:
    code = error.args[0] if isinstance(error, EpiasError) and error.args else None
    if not isinstance(error, EpiasError) or not isinstance(code, str) or not CODE.fullmatch(code):
        return "failed unexpected"
    if code == "market_request_cancelled":
        return "cancelled"
    if response_changed(error):
        return f"changed {code}"
    if error.transport is not None:
        return f"refused {error.transport}"
    if error.http_status is not None:
        return f"refused {error.http_status}"
    return f"failed {code}"


@dataclass(frozen=True)
class Attempt[T]:
    value: T | None
    error: Exception | None
    shapes: dict[EpiasCall, Shape]


def cancelled() -> EpiasError:
    return EpiasError("market_request_cancelled", retryable=False)


class MarketSession:
    """One logical call per console permit, each taken only when no collection work is due."""

    def __init__(self, actor: User, plant: Plant, connection: EpiasConnection) -> None:
        self.actor = actor
        self.plant_id = plant.pk
        self.connection_id = connection.pk
        self.revision = connection.revision
        self.recorder = AnswerRecorder()
        self.client = observed_epias_client(self.recorder)

    def current(self) -> bool:
        return (
            Plant.objects.active().filter(pk=self.plant_id).exists()
            and EpiasConnection.objects.filter(
                pk=self.connection_id, enabled=True, revision=self.revision
            ).exists()
        )

    def authorized(self, current: Callable[[], bool]) -> bool:
        actor = User.objects.filter(pk=self.actor.pk).first()
        return actor is not None and is_platform_admin(actor) and current()

    def _wait_turn(self) -> None:
        started = monotonic()
        while True:
            now = timezone.now()
            account = MarketAccount.objects.filter(pk=1).first()
            if account is not None and any(
                held is not None and held > now
                for held in (account.lease_expires_at, account.provider_pause_until)
            ):
                raise MarketBusyError
            if leading(now) is None:
                return
            if monotonic() - started >= WAIT_LIMIT_SECONDS:
                raise MarketBusyError
            sleep(DISPATCH_POLL_SECONDS)

    def call[T](
        self, body: Callable[[EpiasClient], T], current: Callable[[], bool] | None = None
    ) -> Attempt[T]:
        check = current or self.current
        if not self.authorized(check):
            return Attempt(None, cancelled(), {})
        self._wait_turn()
        started = False
        with self.recorder.read() as shapes:
            try:
                with manual_request(self.actor.pk, current=check):
                    started = True
                    value = body(self.client)
            except Exception as error:
                if isinstance(error, EpiasError) and error.args[0] == "market_account_unavailable":
                    if not started:
                        raise MarketBusyError from None
                    return Attempt(None, cancelled(), shapes)
                return Attempt(None, error, shapes)
        return Attempt(value, None, shapes)


def attempt_lines(
    attempt: Attempt[object],
    primary: EpiasCall,
    outcome: str = "matches",
    hours: tuple[int, int] | None = None,
    suffix: str = "",
) -> list[Line]:
    error = attempt.error
    failing = (
        (error.call if isinstance(error, EpiasError) and error.call else primary)
        if error is not None
        else None
    )
    lines = []
    for call, shape in attempt.shapes.items():
        if call == failing and error is not None:
            lines.append(Line(f"{call}{suffix}", outcome_of(error), shape))
        elif call == primary and error is None:
            lines.append(Line(f"{call}{suffix}", outcome, shape, hours))
        else:
            lines.append(Line(f"{call}{suffix}", "matches", shape))
    if error is not None and failing not in attempt.shapes:
        lines.append(Line(f"{failing}{suffix}", outcome_of(error)))
    if error is None and primary not in attempt.shapes:
        lines.append(Line(f"{primary}{suffix}", outcome, None, hours))
    return lines


def compare(stored: Hours, fresh: Hours, rows: int) -> tuple[str, tuple[int, int]]:
    if not stored:
        return ("not compared" if rows else "unpublished"), (0, 0)
    compared = [hour for hour in stored if hour in fresh]
    differing = sum(fresh[hour] != stored[hour] for hour in compared)
    lost = len(stored) - len(compared)
    stored_total = sum((stored[hour] for hour in compared), Decimal(0))
    fresh_total = sum((fresh[hour] for hour in compared), Decimal(0))
    if lost:
        outcome = f"lost {lost}"
    elif stored_total > 0 and (
        fresh_total >= RESCALE_FACTOR * stored_total or fresh_total * RESCALE_FACTOR <= stored_total
    ):
        outcome = "rescaled"
    else:
        outcome = f"differs {differing}" if differing else "matches"
    return outcome, (len(compared), differing)


def reading_hours(readings: Iterable[Mapping[str, object]]) -> Hours:
    return {
        datetime.fromisoformat(str(row["period_start"])): Decimal(str(row["total_mwh"]))
        for row in readings
        if row.get("total_mwh") is not None
    }


def month_days(first: date) -> tuple[date, date]:
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def settlement_snapshots(connection: EpiasConnection) -> Iterator[EpiasSnapshot]:
    return (
        EpiasSnapshot.objects.filter(
            meter_period_jobs(connection, prefix="job__"),
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            provider_plant__id=connection.settlement_plant_id,
        )
        .order_by("collected_at", "job_id", "attempt", "target_date")
        .iterator()
    )


def stored_meter_hours(
    connection: EpiasConnection, kind: EpiasSourceKind, first: date, last: date
) -> Hours:
    newest: dict[date, EpiasSnapshot] = {}
    for snapshot in EpiasSnapshot.objects.filter(
        connection=connection,
        source_kind=kind,
        provider_plant__id=provider_plant(connection, kind)["id"],
        target_date__range=(first, last),
        complete=True,
    ).order_by("collected_at", "pk"):
        newest[snapshot.target_date] = snapshot
    hours: Hours = {}
    for snapshot in newest.values():
        hours |= reading_hours(snapshot.readings)
    return hours


def meter_plant(connection: EpiasConnection, kind: EpiasSourceKind) -> EpiasPlant:
    identity = provider_plant(connection, kind)
    return EpiasPlant(
        int(str(identity["id"])), connection.eic, connection.name, str(identity["short_name"])
    )


def read_meter(
    session: MarketSession,
    plant: Plant,
    connection: EpiasConnection,
    kind: EpiasSourceKind,
    first: date,
    last: date,
) -> list[Line]:
    call = EpiasCall(kind)
    configuration = plant.current_configuration
    identity = meter_plant(connection, kind)

    def body(client: EpiasClient) -> Hours:
        data = (
            client.fetch_settlement(identity, first, last)
            if kind == EpiasSourceKind.SETTLEMENT_INJECTION
            else client.fetch_day(identity, first)
        )
        if configuration is not None:
            refuse_implausible_energy(
                configuration, ((row.period_start, row.total) for row in data.readings), call
            )
        return {row.period_start: row.total for row in data.readings if row.total is not None}

    attempt = session.call(body)
    if attempt.value is None:
        return attempt_lines(attempt, call)
    shape = attempt.shapes.get(call)
    outcome, hours = compare(
        stored_meter_hours(connection, kind, first, last),
        attempt.value,
        shape.rows if shape is not None else len(attempt.value),
    )
    return attempt_lines(attempt, call, outcome, hours)


def stored_plan_hours(mapping_id: int, day: date) -> Hours:
    snapshot = (
        OfficialScheduleSnapshot.objects.filter(mapping_id=mapping_id, target_date=day)
        .order_by("-retrieved_at", "-pk")
        .first()
    )
    if snapshot is None:
        return {}
    return dict(
        OfficialScheduleHour.objects.filter(snapshot=snapshot).values_list(
            "interval_start", "planned_mwh"
        )
    )


def plan_hours(days: tuple[OfficialKgupDay, ...]) -> Hours:
    if not any(day.hours for day in days):
        return {}
    stamps = tuple(hour.interval_start for hour in days[0].hours)
    if any(tuple(hour.interval_start for hour in day.hours) != stamps for day in days):
        raise EpiasError("epias_official_schedule_partial")
    return dict(zip(stamps, plan_hour_totals(days), strict=True))


def read_plan(
    session: MarketSession, plant: Plant, connection: EpiasConnection, day: date
) -> list[Line]:
    if not session.authorized(session.current):
        return [Line(EpiasCall.PLAN, "cancelled")]
    mapping = current_schedule_mapping(plant.pk, day)
    if mapping is None:
        return [Line(EpiasCall.PLAN, "not exercised no plan link")]

    def linked() -> bool:
        current = current_schedule_mapping(plant.pk, day)
        return session.current() and current is not None and current.pk == mapping.pk

    configuration = plant.current_configuration

    def body(client: EpiasClient) -> Hours:
        hours = plan_hours(read_official_schedule(mapping, day, client, None).days)
        if configuration is not None:
            refuse_implausible_energy(configuration, hours.items(), EpiasCall.PLAN)
        return hours

    attempt = session.call(body, linked)
    if attempt.value is None:
        lines = attempt_lines(attempt, EpiasCall.PLAN)
    else:
        outcome, compared = compare(
            stored_plan_hours(mapping.pk, day), attempt.value, len(attempt.value)
        )
        lines = attempt_lines(attempt, EpiasCall.PLAN, outcome, compared)
    return lines + shape_only_reads(session, mapping, connection, day, linked)


def shape_only_reads(
    session: MarketSession,
    mapping: OfficialScheduleMapping,
    connection: EpiasConnection,
    day: date,
    linked: Callable[[], bool],
) -> list[Line]:
    """The resolution path the link does not use, read with the link's own identities."""
    organizations = tuple(sorted({unit.organization_id for unit in mapping_units(mapping)}))
    shape = " (shape only)"
    if mapping.source == OfficialScheduleSource.EPIAS_PMS:
        units = session.call(
            lambda client: [client.schedule_units(org, day) for org in organizations], linked
        )
        return attempt_lines(units, EpiasCall.UNITS_BY_ORG, suffix=shape)
    lines = []
    if connection.eic:
        eic = connection.eic
        plant_list = session.call(lambda client: client.pms_plant_id(eic, day), linked)
        lines += attempt_lines(plant_list, EpiasCall.PLANT_LIST, suffix=shape)
        if (pms_id := plant_list.value) is not None:
            units_by_plant = session.call(
                lambda client: client.pms_schedule_units(pms_id, day), linked
            )
            lines += attempt_lines(units_by_plant, EpiasCall.UNITS_BY_PLANT, suffix=shape)
    organization_list = session.call(lambda client: client.schedule_organizations(day), linked)
    lines += attempt_lines(organization_list, EpiasCall.ORGANIZATION_LIST, suffix=shape)
    unit_check = session.call(
        lambda client: client.bulk_schedule_units(organizations[:SCHEDULE_ORG_BATCH], day),
        linked,
    )
    return lines + attempt_lines(unit_check, EpiasCall.UNIT_CHECK, suffix=shape)


@dataclass(frozen=True)
class Periods:
    realtime_day: date | None
    plan_day: date | None
    settlement_month: date | None


def check_responses(
    session: MarketSession,
    plant: Plant,
    connection: EpiasConnection,
    periods: Periods,
    lines: list[Line],
) -> None:
    """Appends one line per call as it is read, so a stop for a busy account keeps them."""
    for call, read in (
        (EpiasCall.REALTIME_DIRECTORY, lambda client: client.list_plants()),
        (EpiasCall.SETTLEMENT_DIRECTORY, lambda client: client.list_settlement_plants()),
    ):
        lines += attempt_lines(session.call(read), call)
    if periods.realtime_day is None:
        lines.append(Line(EpiasCall.REALTIME_GENERATION, "not exercised no period"))
    else:
        day = periods.realtime_day
        lines += read_meter(
            session, plant, connection, EpiasSourceKind.REALTIME_GENERATION, day, day
        )
    if periods.settlement_month is None:
        lines.append(Line(EpiasCall.SETTLEMENT_INJECTION, "not exercised no period"))
    elif connection.settlement_plant_id is None:
        lines.append(Line(EpiasCall.SETTLEMENT_INJECTION, "not exercised no settlement plant"))
    else:
        lines += read_meter(
            session,
            plant,
            connection,
            EpiasSourceKind.SETTLEMENT_INJECTION,
            *month_days(periods.settlement_month),
        )
    if periods.plan_day is None:
        lines.append(Line(EpiasCall.PLAN, "not exercised no period"))
    else:
        lines += read_plan(session, plant, connection, periods.plan_day)


def sign_in_first(session: MarketSession, lines: list[Line]) -> list[Line]:
    sign_in = next(
        (line for line in lines if line.label == EpiasCall.SIGN_IN),
        Line(
            EpiasCall.SIGN_IN,
            "matches" if session.recorder.signed_in_during_read else "not exercised cached ticket",
        ),
    )
    return [sign_in, *(line for line in lines if line.label != EpiasCall.SIGN_IN)]


@dataclass
class StoredRead:
    collected_at: datetime
    complete: bool = True
    hours: Hours = field(default_factory=dict)


def stored_settlement_reads(connection: EpiasConnection) -> dict[date, list[StoredRead]]:
    """Each job attempt is one provider read; reads are grouped by the month they cover."""
    reads: dict[date, dict[tuple[int, int], StoredRead]] = {}
    for snapshot in settlement_snapshots(connection):
        month = reads.setdefault(snapshot.target_date.replace(day=1), {})
        read = month.setdefault(
            (snapshot.job_id, snapshot.attempt), StoredRead(snapshot.collected_at)
        )
        read.collected_at = min(read.collected_at, snapshot.collected_at)
        read.complete = read.complete and snapshot.complete
        read.hours |= reading_hours(snapshot.readings)
    return {
        first: sorted(month.values(), key=lambda read: read.collected_at)
        for first, month in sorted(reads.items())
    }


def month_hours(first: date) -> set[datetime]:
    _, last = month_days(first)
    return {
        local_midnight(first + timedelta(days=offset)) + timedelta(hours=hour)
        for offset in range((last - first).days + 1)
        for hour in range(24)
    }


def stored_line(first: date, reads: list[StoredRead]) -> str:
    _, last = month_days(first)
    covered = set().union(*(read.hours for read in reads))
    compared: set[datetime] = set()
    differing: dict[datetime, StoredRead] = {}
    agreeing: dict[datetime, StoredRead] = {}
    baseline = next((read for read in reads if read.complete), None)
    if baseline is not None:
        agreeing = dict.fromkeys(baseline.hours, baseline)
        for read in reads[reads.index(baseline) + 1 :]:
            for hour, value in read.hours.items():
                if hour not in baseline.hours:
                    continue
                compared.add(hour)
                if hour in differing:
                    continue
                if value != baseline.hours[hour]:
                    differing[hour] = read
                else:
                    agreeing[hour] = read
    bounds = Counter(
        (days_after(last, agreeing[hour].collected_at), days_after(last, read.collected_at))
        for hour, read in differing.items()
    )
    return (
        f"stored {first:%Y-%m}: reads {len(reads)}, "
        f"incomplete {sum(not read.complete for read in reads)} | "
        f"hours compared {len(compared)}, changed {len(differing)}, "
        f"never covered {len(month_hours(first) - covered)}"
    ) + "".join(
        f" | {count} hours changed between day {agreed} and day {changed}"
        for (agreed, changed), count in sorted(bounds.items())
    )


REREAD_MONTHS = (6, 5, 4)


def settlement_reread(
    identity: EpiasPlant, first: date, last: date
) -> Callable[[EpiasClient], Hours]:
    def body(client: EpiasClient) -> Hours:
        data = client.fetch_settlement(identity, first, last)
        return {row.period_start: row.total for row in data.readings if row.total is not None}

    return body


def settlement_corrections(
    session: MarketSession, connection: EpiasConnection, lines: list[str]
) -> bool:
    """Appends the stored history, then re-reads the months the nightly job never revisits."""
    reads = stored_settlement_reads(connection)
    lines += [stored_line(first, month) for first, month in reads.items()]
    today = timezone.localdate(timezone=TIMEZONE)
    identity = meter_plant(connection, EpiasSourceKind.SETTLEMENT_INJECTION)
    completed = True
    for count in REREAD_MONTHS:
        first, last = month_days(months_back(today.replace(day=1), count))
        label = f"re-read {first:%Y-%m}"
        stored = reads.get(first)
        if not stored:
            lines.append(f"{label}: no baseline")
            continue
        baseline: Hours = {}
        for read in stored:
            baseline |= read.hours
        attempt = session.call(settlement_reread(identity, first, last))
        if attempt.value is None:
            completed = False
            lines.append(f"{label}: {outcome_of(attempt.error or cancelled())}")
            continue
        fresh = attempt.value
        compared = [hour for hour in baseline if hour in fresh]
        changed = sum(fresh[hour] != baseline[hour] for hour in compared)
        lines.append(
            f"{label}: hours compared {len(compared)}, changed {changed}, "
            f"missing {len(baseline) - len(compared)} | "
            f"newest stored read day {days_after(last, stored[-1].collected_at)}, "
            f"today day {(today - last).days}"
        )
    return completed


def local_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, TIMEZONE)


def days_after(end: date, at: datetime) -> int:
    return (at.astimezone(TIMEZONE).date() - end).days


def months_back(first: date, count: int) -> date:
    for _ in range(count):
        first = (first - timedelta(days=1)).replace(day=1)
    return first


def refuse(message: str) -> CommandError:
    return CommandError(message, returncode=2)


def enabled_connection(plant: Plant) -> EpiasConnection:
    connection = (
        EpiasConnection.objects.select_related("plant").filter(plant=plant, enabled=True).first()
    )
    if connection is None:
        raise refuse(f"Plant {plant.pk} has no enabled market connection.")
    return connection


def busy() -> CommandError:
    return refuse(BUSY)
