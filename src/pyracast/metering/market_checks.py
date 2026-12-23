"""Read-only market checks for the host: provider answers are counted and compared, never shown."""

import re
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from time import monotonic, sleep

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db.models import Q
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
    response_changed,
)
from pyracast.metering.client import build_epias_client
from pyracast.metering.market_admission import manual_request
from pyracast.metering.market_priority import leading
from pyracast.metering.meter_periods import meter_period_jobs, settlement_collection_eligible
from pyracast.metering.models import (
    EpiasConnection,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    MeterWithdrawal,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_knowledge import latest_receipts, mapping_units
from pyracast.metering.official_schedule_publication import (
    CoherentPlan,
    PlanPublication,
    WithheldPlan,
    validated_plan_publication,
)
from pyracast.metering.official_schedules import (
    current_schedule_mapping,
    read_official_schedule,
)
from pyracast.metering.plausibility import refuse_implausible_energy, without_negative_hours
from pyracast.metering.scheduler import provider_plant
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.provider_readings import decode_provider_hour

WAIT_LIMIT_SECONDS = 600
BUSY = "market account busy"
RESCALE_FACTOR = 10
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
SIGN_IN_FAILED = "not exercised sign-in failed"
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
    if isinstance(value, int | float | Decimal):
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
        self.answered_during_read = False

    def signed_in(self) -> None:
        if self._shapes is not None:
            self.signed_in_during_read = True

    def answered(self, call: EpiasCall, payload: object) -> None:
        if self._shapes is not None:
            self.answered_during_read = True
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
    """One line per call: the call that failed, else the primary call, carries the result; a
    failed sign-in has a line of its own and leaves the primary call not exercised."""
    error = attempt.error
    failing = error.call if isinstance(error, EpiasError) and error.call else primary
    lines: list[Line] = []
    if error is None:
        subject, result = primary, outcome
    elif failing == EpiasCall.SIGN_IN:
        lines.append(Line(EpiasCall.SIGN_IN, outcome_of(error)))
        subject, result, hours = primary, SIGN_IN_FAILED, None
    else:
        subject, result, hours = failing, outcome_of(error), None
    shapes = {**attempt.shapes, subject: attempt.shapes.get(subject)}
    return lines + [
        Line(f"{call}{suffix}", result, shape, hours)
        if call == subject
        else Line(f"{call}{suffix}", "matches", shape)
        for call, shape in shapes.items()
    ]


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


def reading_hours(snapshot: EpiasSnapshot) -> Hours:
    """Stored hours the measurement reader itself would read, each total kept as its exact
    decimal."""
    hours: Hours = {}
    for row in snapshot.readings:
        reading = decode_provider_hour(row, snapshot.target_date, TIMEZONE)
        if reading is not None and isinstance(row, dict):
            hours[reading.start] = Decimal(str(row["total_mwh"]))
    return hours


def stored_earlier(column: str, before: datetime | None) -> Q:
    return Q() if before is None else Q(**{f"{column}__lt": before})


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
    connection: EpiasConnection,
    kind: EpiasSourceKind,
    first: date,
    last: date,
    before: datetime | None,
) -> Hours:
    snapshots = list(
        EpiasSnapshot.objects.filter(
            meter_period_jobs(connection, prefix="job__"),
            stored_earlier("collected_at", before),
            source_kind=kind,
            provider_plant__id=provider_plant(connection, kind)["id"],
            target_date__range=(first, last),
            complete=True,
        ).order_by("collected_at", "pk")
    )
    notices = MeterWithdrawal.by_publication(
        {s.meter_publication_id for s in snapshots if s.meter_publication_id is not None},
        before or timezone.now(),
    )
    hours: Hours = {}
    for snapshot in snapshots:
        excluded = notices.get(snapshot.meter_publication_id or 0, [])
        for hour, value in reading_hours(snapshot).items():
            if not any(w.starts_at <= hour < w.ends_at for w in excluded):
                hours[hour] = value
    return hours


def meter_plant(connection: EpiasConnection, kind: EpiasSourceKind) -> EpiasPlant:
    identity = provider_plant(connection, kind)
    return EpiasPlant(
        int(str(identity["id"])), connection.eic, connection.name, str(identity["short_name"])
    )


def meter_read(
    identity: EpiasPlant,
    kind: EpiasSourceKind,
    first: date,
    last: date,
    configuration: PlantConfiguration | None,
) -> Callable[[EpiasClient], Hours]:
    """A meter answer validated as the collection validates it before storing."""

    def body(client: EpiasClient) -> Hours:
        data = (
            client.fetch_settlement(identity, first, last)
            if kind == EpiasSourceKind.SETTLEMENT_INJECTION
            else client.fetch_day(identity, first)
        )
        readings = data.readings
        if configuration is not None:
            readings = without_negative_hours(configuration, readings)
            refuse_implausible_energy(
                configuration,
                ((row.period_start, row.total) for row in readings),
                EpiasCall(kind),
            )
        return {row.period_start: row.total for row in readings if row.total is not None}

    return body


def read_meter(
    session: MarketSession,
    plant: Plant,
    connection: EpiasConnection,
    kind: EpiasSourceKind,
    first: date,
    last: date,
    before: datetime | None,
) -> list[Line]:
    call = EpiasCall(kind)
    read = meter_read(meter_plant(connection, kind), kind, first, last, plant.current_configuration)
    attempt = session.call(
        read,
        lambda: (
            session.current()
            and (
                kind != EpiasSourceKind.SETTLEMENT_INJECTION
                or settlement_collection_eligible(connection)
            )
        ),
    )
    if attempt.value is None:
        return attempt_lines(attempt, call)
    shape = attempt.shapes.get(call)
    outcome, hours = compare(
        stored_meter_hours(connection, kind, first, last, before),
        attempt.value,
        shape.rows if shape is not None else len(attempt.value),
    )
    return attempt_lines(attempt, call, outcome, hours)


def stored_plan_hours(mapping_id: int, day: date, before: datetime | None) -> Hours:
    latest = latest_receipts(
        ScheduleReceipt.objects.filter(
            stored_earlier("retrieved_at", before), mapping_id=mapping_id, target_date=day
        )
    )
    return dict(
        OfficialScheduleHour.objects.filter(
            snapshot_id__in=latest.filter(outcome="coherent").values("snapshot_id")
        ).values_list("interval_start", "planned_mwh")
    )


def read_plan(
    session: MarketSession,
    plant: Plant,
    connection: EpiasConnection,
    day: date,
    before: datetime | None,
    lines: list[Line],
) -> None:
    if not session.authorized(session.current):
        lines.append(Line(EpiasCall.PLAN, "cancelled"))
        return
    mapping = current_schedule_mapping(plant.pk, day)
    if mapping is None:
        lines.append(Line(EpiasCall.PLAN, "not exercised no plan link"))
        return

    def linked() -> bool:
        current = current_schedule_mapping(plant.pk, day)
        return session.current() and current is not None and current.pk == mapping.pk

    configuration = plant.current_configuration

    def body(client: EpiasClient) -> PlanPublication:
        return validated_plan_publication(
            read_official_schedule(mapping, day, client, None), configuration
        )

    attempt = session.call(body, linked)
    if attempt.value is None:
        lines += attempt_lines(attempt, EpiasCall.PLAN)
    elif isinstance(attempt.value, WithheldPlan):
        lines += attempt_lines(attempt, EpiasCall.PLAN, "withheld", None)
    else:
        hours = attempt.value.hours if isinstance(attempt.value, CoherentPlan) else {}
        outcome, compared = compare(stored_plan_hours(mapping.pk, day, before), hours, len(hours))
        lines += attempt_lines(attempt, EpiasCall.PLAN, outcome, compared)
    shape_only_reads(session, mapping, connection, day, linked, lines, _exercised_calls(attempt))


def _exercised_calls(attempt: Attempt[object]) -> frozenset[EpiasCall]:
    failed = (
        {attempt.error.call}
        if isinstance(attempt.error, EpiasError) and attempt.error.call is not None
        else set()
    )
    return frozenset(attempt.shapes) | failed


def shape_only_reads(
    session: MarketSession,
    mapping: OfficialScheduleMapping,
    connection: EpiasConnection,
    day: date,
    linked: Callable[[], bool],
    lines: list[Line],
    exercised: frozenset[EpiasCall],
) -> None:
    """Resolution calls not already exercised by the link's own read, using its own identities."""
    organizations = tuple(sorted({unit.organization_id for unit in mapping_units(mapping)}))
    shape = " (shape only)"
    if EpiasCall.PLANT_LIST not in exercised:
        plant_list = session.call(lambda client: client.pms_plant_id(connection.eic, day), linked)
        lines += attempt_lines(plant_list, EpiasCall.PLANT_LIST, suffix=shape)
        if (pms_id := plant_list.value) is not None:
            units_by_plant = session.call(
                lambda client: client.pms_schedule_units(pms_id, day), linked
            )
            lines += attempt_lines(units_by_plant, EpiasCall.UNITS_BY_PLANT, suffix=shape)
    checks: tuple[tuple[EpiasCall, Callable[[EpiasClient], object]], ...] = (
        (
            EpiasCall.UNITS_BY_ORG,
            lambda client: [client.schedule_units(org, day) for org in organizations],
        ),
        (EpiasCall.ORGANIZATION_LIST, lambda client: client.schedule_organizations(day)),
        (
            EpiasCall.UNIT_CHECK,
            lambda client: client.bulk_schedule_units(organizations[:SCHEDULE_ORG_BATCH], day),
        ),
    )
    for call, body in checks:
        if call not in exercised:
            lines += attempt_lines(session.call(body, linked), call, suffix=shape)


@dataclass(frozen=True)
class Periods:
    realtime_day: date | None
    plan_day: date | None
    settlement_month: date | None
    stored_before: datetime | None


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
            session,
            plant,
            connection,
            EpiasSourceKind.REALTIME_GENERATION,
            day,
            day,
            periods.stored_before,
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
            periods.stored_before,
        )
    if periods.plan_day is None:
        lines.append(Line(EpiasCall.PLAN, "not exercised no period"))
    else:
        read_plan(session, plant, connection, periods.plan_day, periods.stored_before, lines)


def sign_in_first(session: MarketSession, lines: list[Line]) -> list[Line]:
    """One sign-in line: its first failure, else how the answers were signed in; none before any
    answer."""
    calls = [line for line in lines if line.label != EpiasCall.SIGN_IN]
    failed = next((line for line in lines if line.label == EpiasCall.SIGN_IN), None)
    recorder = session.recorder
    if failed is not None:
        return [failed, *calls]
    if recorder.signed_in_during_read:
        return [Line(EpiasCall.SIGN_IN, "matches"), *calls]
    if recorder.answered_during_read:
        return [Line(EpiasCall.SIGN_IN, "not exercised cached ticket"), *calls]
    return calls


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
        read.hours |= reading_hours(snapshot)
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


@dataclass(frozen=True)
class Observation:
    value: Decimal
    read_at: datetime


@dataclass
class HourHistory:
    """Each hour's latest value with the last read that carried it, and every change between
    two reads bounded in days after the month's end; a read without the hour leaves it as it was."""

    month_end: date
    latest: dict[datetime, Observation] = field(default_factory=dict)
    compared: set[datetime] = field(default_factory=set)
    changed: set[datetime] = field(default_factory=set)
    changes: Counter[tuple[int, int]] = field(default_factory=Counter)

    def add(self, hours: Hours, read_at: datetime) -> None:
        for hour, value in hours.items():
            previous = self.latest.get(hour)
            self.latest[hour] = Observation(value, read_at)
            if previous is None:
                continue
            self.compared.add(hour)
            if value != previous.value:
                self.changed.add(hour)
                bounds = (
                    days_after(self.month_end, previous.read_at),
                    days_after(self.month_end, read_at),
                )
                self.changes[bounds] += 1

    def counts(self) -> str:
        return f"hours compared {len(self.compared)}, changed {len(self.changed)}"

    def change_bounds(self) -> str:
        return "".join(
            f" | changes between day {agreed} and day {changed}: {count}"
            for (agreed, changed), count in sorted(self.changes.items())
        )


def stored_line(first: date, reads: list[StoredRead]) -> str:
    _, last = month_days(first)
    history = HourHistory(last)
    baseline = next((index for index, read in enumerate(reads) if read.complete), len(reads))
    for read in reads[baseline:]:
        history.add(read.hours, read.collected_at)
    covered = set().union(*(read.hours for read in reads))
    return (
        f"stored {first:%Y-%m}: reads {len(reads)}, "
        f"incomplete {sum(not read.complete for read in reads)} | {history.counts()}, "
        f"never covered {len(month_hours(first) - covered)}"
    ) + history.change_bounds()


REREAD_MONTHS = (6, 5, 4)


def settlement_corrections(
    session: MarketSession, connection: EpiasConnection, lines: list[str]
) -> bool:
    """Appends the stored history, then re-reads the months the nightly job never revisits;
    true only when all of them were re-read."""
    reads = stored_settlement_reads(connection)
    lines += [stored_line(first, month) for first, month in reads.items()]
    today = timezone.localdate(timezone=TIMEZONE)
    identity = meter_plant(connection, EpiasSourceKind.SETTLEMENT_INJECTION)
    configuration = connection.plant.current_configuration
    completed = True
    for count in REREAD_MONTHS:
        first, last = month_days(months_back(today.replace(day=1), count))
        label = f"re-read {first:%Y-%m}"
        stored = HourHistory(last)
        for read in reads.get(first, []):
            stored.add(read.hours, read.collected_at)
        if not stored.latest:
            completed = False
            lines.append(f"{label}: no baseline")
            continue
        kind = EpiasSourceKind.SETTLEMENT_INJECTION
        attempt = session.call(
            meter_read(identity, kind, first, last, configuration),
            lambda: session.current() and settlement_collection_eligible(connection),
        )
        if attempt.value is None:
            completed = False
            lines.append(f"{label}: {outcome_of(attempt.error or cancelled())}")
            continue
        reread = HourHistory(last, dict(stored.latest))
        reread.add(attempt.value, timezone.now())
        newest = max(observation.read_at for observation in stored.latest.values())
        lines.append(
            f"{label}: {reread.counts()}, missing {len(stored.latest) - len(reread.compared)} | "
            f"newest stored read day {days_after(last, newest)}, "
            f"today day {(today - last).days}{reread.change_bounds()}"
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
