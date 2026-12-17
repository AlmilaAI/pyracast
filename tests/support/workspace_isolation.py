import gzip
import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import cache
from itertools import batched, count
from types import SimpleNamespace
from typing import Any, Literal, Self
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, models, transaction
from django.test import Client
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.utils import timezone
from dramatiq import Actor as QueueActor
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker
from psycopg import sql

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import RESEND
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    SupportChange,
    SupportRead,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.api.permissions import PLANT, REGION, TENANT
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.queries import request_detail
from pyracast.epias import AUTH_URL, TIMEZONE
from pyracast.forecasts.models import RequestAttempt
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    HostedRunRecheck,
    MorningOpportunity,
    WeatherAcquisitionConflict,
    WeatherArchiveFloor,
    WeatherDiscoveryCursor,
    WeatherExtensionDay,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherGridChange,
    WeatherGridDisposition,
    WeatherIncident,
    WeatherPeriod,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.incidents.models import IncidentRevision, OutageCandidateEvidence, PlantIncident
from pyracast.incidents.operations import create_incident
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.market_admission import reserve
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnectionRevision,
    EpiasSnapshot,
    MarketAccount,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts import (
    retrospective_reconcile,
    weather_extension_discovery,
    weather_history_reconcile,
)
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_history_delivery import deliver_weather_feed
from pyracast.notifications.models import (
    NotificationDelivery,
    ReminderMemberRole,
    ReminderRecipient,
)
from pyracast.openmeteo.series import Point
from pyracast.orchestration.dispatcher import dispatch_cycle, phases
from pyracast.orchestration.kinds import METERING, METHOD_ISSUE, register_actors
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Row, capacity_rows, current_capacity
from pyracast.plants.models import (
    BalanceGroupMembership,
    MarketParticipant,
    MethodIssue,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantRegime,
    PlantRegimeRow,
    ProductionImport,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_changes import change_production
from pyracast.plants.regime import latest_regime, regime_rows
from pyracast.platform_admin.plant_review import _has_verified_market_code
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from pyracast.trash import restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, address, labelled
from tests.support.epias import TICKET
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.meter_periods import CODE, OTHER_CODE
from tests.support.method_issues import capacity_of, enrol_capacity, enroll
from tests.support.notifications import confirmed_save
from tests.support.production_changes import edit
from tests.support.series_reads import ROWS, SeriesReads, local_day
from tests.support.support_visits import editing_on, operator_in_visit, support_headers
from tests.support.weather_acquisitions import platform_observations
from tests.support.weather_loads import Clock, complete_horizon, request_key, weather_answer
from tests.support.workspace_screens import (
    DISTRIBUTION,
    WorkspaceScreens,
    client_for,
    workspace_screens,
)

type Actor = Literal["administrator", "viewer", "visit"]
ACTORS: tuple[Actor, ...] = ("administrator", "viewer", "visit")
# A's own capacity list runs on past B's: B's plant has no such revision or entry.
A_ONLY_ROW = Row(3, date(2026, 12, 31), 76, 100)
# A site of A's at a point where B has none.
A_ONLY_POINT = (38.9, 31.9)
METERED_DAY = -2


@dataclass(frozen=True)
class WorkspaceObjects:
    screens: WorkspaceScreens
    canary: str
    rejected: Region
    incident: PlantIncident
    location_change: RegionLocationChangeRequest
    issue: MethodIssue
    observation: ProductionObservation
    production_import: ProductionImport
    import_job: ProductionImportJob
    hourly_meter_mwh: float
    code_proposal: PlantCodeProposal
    participant: MarketParticipant
    balance_group: BalanceGroupMembership

    @property
    def tenant_id(self) -> int:
        return self.screens.tenant.pk

    @property
    def plant(self) -> Plant:
        return self.screens.plant

    @property
    def region_id(self) -> int:
        return self.screens.plant.region_id

    @property
    def configuration_id(self) -> int:
        configuration_id = Plant.objects.get(pk=self.plant.pk).current_configuration_id
        assert configuration_id is not None
        return configuration_id

    @property
    def capacity_revision(self) -> int:
        return capacity_of(self.plant).revision

    @property
    def last_capacity_entry(self) -> int:
        return capacity_rows(capacity_of(self.plant))[-1].entry

    @property
    def regime_revision(self) -> int:
        regime = latest_regime(self.plant.pk)
        assert regime is not None
        return regime.revision

    @property
    def last_regime_entry(self) -> int:
        regime = latest_regime(self.plant.pk)
        assert regime is not None
        return regime_rows(regime)[-1].entry

    @property
    def proposal(self) -> ChangeRequest:
        return self.screens.proposal

    @property
    def administrator_membership(self) -> Membership:
        return Membership.objects.get(tenant_id=self.tenant_id, user=self.screens.admin)

    @property
    def viewer_membership(self) -> Membership:
        return Membership.objects.get(tenant_id=self.tenant_id, user=self.screens.viewer)

    def region_ids(self) -> set[int]:
        return set(Region.objects.filter(tenant_id=self.tenant_id).values_list("pk", flat=True))


def _pending_location_change(screens: WorkspaceScreens, canary: str) -> RegionLocationChangeRequest:
    region = Region.objects.get(pk=screens.second.region_id)
    return RegionLocationChangeRequest.objects.create(
        region=region,
        requested_by=screens.admin,
        base_revision=region.revision,
        latitude=39.2,
        longitude=32.2,
        timezone="Europe/Istanbul",
        reason=labelled("Move to the measured point", canary),
    )


def _rejected_region(screens: WorkspaceScreens, canary: str) -> Region:
    region = submit_region(
        Member(screens.admin),
        screens.tenant.pk,
        name=labelled("Rejected site", canary),
        latitude=39.5,
        longitude=31.5,
    )
    decide_review(
        screens.system.admin, region.pk, "reject", reason=labelled("Add the details", canary)
    )
    return Region.objects.get(pk=region.pk)


def _active_incident(screens: WorkspaceScreens, canary: str) -> PlantIncident:
    return create_incident(
        Member(screens.admin),
        screens.tenant.pk,
        screens.plant.region_id,
        screens.plant.pk,
        idempotency_key=uuid4(),
        kind="inverter",
        title=labelled("Inverter still isolated", canary),
        notes=labelled("Waiting for the spare part", canary),
        starts_at=NOW - timedelta(hours=2),
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )


def _administrator_address(screens: WorkspaceScreens, canary: str) -> None:
    administrator = screens.admin
    administrator.email = address("administrator", canary)
    administrator.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=administrator, email=administrator.email, verified=True, primary=True
    )


def _site_only_a_holds(screens: WorkspaceScreens, canary: str) -> None:
    latitude, longitude = A_ONLY_POINT
    submit_region(
        Member(screens.admin),
        screens.tenant.pk,
        name=labelled("Site of the other workspace", canary),
        latitude=latitude,
        longitude=longitude,
    )


def workspace_objects(monkeypatch: pytest.MonkeyPatch, *, canary: str = "") -> WorkspaceObjects:
    screens = workspace_screens(monkeypatch, label=canary)
    _administrator_address(screens, canary)
    if canary:
        _site_only_a_holds(screens, canary)
    system, plant = screens.system, screens.plant
    WorkspaceInvitation.objects.filter(pk=screens.invitation.pk).update(
        created_at=NOW - 2 * RESEND.window
    )
    OutageCandidateEvidence.objects.create(
        candidate=screens.candidate,
        revision=1,
        # The stop began an hour before the recorded outage: a new outage may cover that hour.
        support=[[(NOW - timedelta(hours=5)).isoformat(), (NOW - timedelta(hours=3)).isoformat()]],
    )
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    if canary:
        enrol_capacity(plant, system.admin, NOW - timedelta(days=9), (*ROWS, A_ONLY_ROW))
    plant.refresh_from_db()
    observation = ProductionObservation.objects.get(plant=plant)
    production_import = ProductionImport.objects.create(
        plant=plant,
        import_key=uuid4(),
        file_sha256="a" * 64 if canary else "b" * 64,
        file_name=labelled("meter.csv", canary),
        unit="MWh",
        interval_minutes=60,
        measurement_basis=observation.measurement_basis,
        imported_by=screens.admin,
    )
    config = plant.current_configuration
    assert config
    payload = production_import_bytes()
    import_job = ProductionImportJob.objects.create(
        plant=plant,
        actor=screens.admin,
        configuration=config,
        code_run=config.code_run,
        measurement_basis=config.measurement_basis,
        capacity_revision=current_capacity(plant.pk).revision,
        status="review",
        file_format="csv",
        file_bytes=payload,
        file_name=production_import.file_name,
        file_size=len(payload),
        file_sha256=hashlib.sha256(payload).hexdigest(),
        cutoff_at=NOW,
        expires_at=NOW + timedelta(days=1),
        available_at=NOW,
        review={"questions": [], "column_options": []},
        refused_csv_gz=gzip.compress(
            f",2,2026-11-09 11:00,{canary}value,unreadable_value\n".encode()
        ),
    )
    series = SeriesReads(system, plant, facts, Client())
    issue = series.issue(1)
    # Each workspace meters its own amount, so a report can only show the figures of one.
    hourly_meter_mwh = 3.0 if canary else 2.0
    series.meter(METERED_DAY, hourly_meter_mwh)
    series.retrospective(METERED_DAY, time(8, 50))
    code_proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic="40W000000000123R" if canary else "40W000000000788C",
        proposed_by=system.member,
        proposed_at=NOW,
        origin=ActingRole.WORKSPACE,
        available_at=NOW,
    )
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=NOW,
        actor=screens.admin,
        origin="workspace",
    )
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=1,
        first_day=date(2025, 1, 1),
        licence_kind="licensed",
        seller="self",
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=2,
        first_day=date(2026, 12, 1),
        licence_kind="licensed",
        seller="aggregator",
        aggregator_name=labelled("Future Aggregator", canary),
        field_sources={
            "licence_kind": "declared",
            "seller": "declared",
            "aggregator_name": "declared",
        },
    )
    if canary:
        extra_regime = PlantRegime.objects.create(
            plant=plant,
            revision=2,
            recorded_at=NOW,
            actor=screens.admin,
            origin="workspace",
        )
        for entry, day, seller in (
            (1, date(2025, 1, 1), "self"),
            (2, date(2026, 12, 1), "aggregator"),
            (3, date(2026, 12, 31), "other"),
        ):
            PlantRegimeRow.objects.create(
                regime=extra_regime,
                plant=plant,
                entry=entry,
                first_day=day,
                licence_kind="licensed",
                seller=seller,
                field_sources={"licence_kind": "declared", "seller": "declared"},
            )
    participant = MarketParticipant.objects.create(
        tenant=screens.tenant,
        organization_id=9101 if canary else 9102,
        name=labelled("Workspace Energy Co", canary),
        revision=2 if canary else 1,
        field_sources={"organization_id": "declared", "name": "declared"},
        updated_by=screens.admin,
    )
    balance_group = BalanceGroupMembership.objects.create(
        participant=participant,
        tenant=screens.tenant,
        starts_on=date(2026, 1, 1),
        ends_before=date(2026, 6, 1),
        group_name=labelled("Workspace Balance Group", canary),
        group_code="BG-A" if canary else "BG-B",
        field_sources={
            "starts_on": "declared",
            "ends_before": "declared",
            "group_name": "declared",
            "group_code": "declared",
        },
        recorded_by=screens.admin,
    )
    return WorkspaceObjects(
        screens,
        canary,
        _rejected_region(screens, canary),
        _active_incident(screens, canary),
        _pending_location_change(screens, canary),
        issue,
        observation,
        production_import,
        import_job,
        hourly_meter_mwh,
        code_proposal,
        participant,
        balance_group,
    )


@dataclass(frozen=True)
class WorkspacePair:
    a: WorkspaceObjects
    b: WorkspaceObjects
    clients: Mapping[Actor, Client]
    visit: SupportVisit
    a_ids: range
    a_rows: frozenset[tuple[str, str]]

    @property
    def absent(self) -> int:
        # Above every id and plant-local number, and above every id a positive write takes.
        return self.a_ids.stop + 1_000_000

    def headers(self, actor: Actor) -> dict[str, str]:
        return support_headers(self.clients["visit"], self.visit) if actor == "visit" else {}


def _next_id_above_every_sequence() -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT coalesce(max(last_value), 0) + 1 FROM pg_sequences WHERE schemaname = 'public'"
        )
        row = cursor.fetchone()
        assert row is not None
        start = int(row[0])
        cursor.execute(
            "SELECT setval(format('%%I.%%I', schemaname, sequencename)::regclass, %s, false)"
            " FROM pg_sequences WHERE schemaname = 'public'",
            [start],
        )
    return start


def build_pair(monkeypatch: pytest.MonkeyPatch) -> WorkspacePair:
    b = workspace_objects(monkeypatch)
    operator, visit = operator_in_visit(b.screens.tenant)
    editing_on(operator, visit)
    clients: dict[Actor, Client] = {
        "administrator": client_for(b.screens.admin),
        "viewer": client_for(b.screens.viewer),
        "visit": operator,
    }
    before = set(database_fingerprint())
    start = _next_id_above_every_sequence()
    a = workspace_objects(monkeypatch, canary=f"canary-a-{uuid4().hex}")
    for member in (a.screens.admin, a.screens.viewer):
        assert client_for(member).get("/api/session/").status_code == 200
    stop = _next_id_above_every_sequence()
    a_rows = frozenset(set(database_fingerprint()) - before)
    return WorkspacePair(a, b, clients, visit, range(start, stop), a_rows)


SUPPORT_READS = SupportRead._meta.db_table
SUPPORT_CHANGES = SupportChange._meta.db_table
# A request may change only its caller's own rows here: the session it saves and its device.
SESSION_TABLES: Mapping[str, str] = {
    "django_session": "session_key",
    "usersessions_usersession": "session_key",
}


def session_rows(session_keys: set[str]) -> frozenset[tuple[str, str]]:
    return frozenset((table, key) for table in SESSION_TABLES for key in session_keys)


def _tables() -> list[tuple[str, list[str]]]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, array_remove(array_agg(a.attname ORDER BY k.ord), NULL)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary
            LEFT JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
            LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
            WHERE n.nspname = 'public' AND c.relkind = 'r'
            GROUP BY c.relname
            ORDER BY c.relname
            """
        )
        return [
            (name, [SESSION_TABLES[name]] if name in SESSION_TABLES else list(keys))
            for name, keys in cursor.fetchall()
        ]


def _key(columns: list[str]) -> sql.Composable:
    if not columns:
        return sql.SQL("md5(t::text)")
    return sql.SQL("({})::text").format(
        sql.SQL(", ").join(sql.Identifier("t", column) for column in columns)
    )


def database_fingerprint() -> dict[tuple[str, str], str]:
    """Every row of the application schema, keyed by table and primary key."""
    tables = _tables()
    statement = sql.SQL(" UNION ALL ").join(
        sql.SQL("SELECT {}, {}, md5(t::text) FROM {} t").format(
            sql.Literal(name), _key(keys), sql.Identifier(name)
        )
        for name, keys in tables
    )
    with connection.cursor() as cursor:
        cursor.execute(statement)
        return {(table, key): digest for table, key, digest in cursor.fetchall()}


@dataclass(frozen=True)
class RowChanges:
    added: frozenset[tuple[str, str]]
    changed: frozenset[tuple[str, str]]
    removed: frozenset[tuple[str, str]]

    def __bool__(self) -> bool:
        return bool(self.added or self.changed or self.removed)

    def without(self, rows: frozenset[tuple[str, str]]) -> RowChanges:
        return RowChanges(self.added - rows, self.changed - rows, self.removed - rows)

    def of(self, table: str) -> RowChanges:
        def kept(keys: frozenset[tuple[str, str]]) -> frozenset[tuple[str, str]]:
            return frozenset(key for key in keys if key[0] == table)

        return RowChanges(kept(self.added), kept(self.changed), kept(self.removed))


def row_changes(
    before: dict[tuple[str, str], str], after: dict[tuple[str, str], str]
) -> RowChanges:
    return RowChanges(
        frozenset(after.keys() - before.keys()),
        frozenset(key for key in before.keys() & after.keys() if before[key] != after[key]),
        frozenset(before.keys() - after.keys()),
    )


def rows_as_json(keys: frozenset[tuple[str, str]]) -> list[dict[str, Any]]:
    tables = dict(_tables())
    rows: list[dict[str, Any]] = []
    with connection.cursor() as cursor:
        for table in sorted({table for table, _ in keys}):
            cursor.execute(
                sql.SQL("SELECT row_to_json(t) FROM {} t WHERE {} = ANY(%s)").format(
                    sql.Identifier(table), _key(tables[table])
                ),
                [[key for name, key in keys if name == table]],
            )
            rows.extend({"table": table, **row} for (row,) in cursor.fetchall())
    return rows


type Values = Mapping[str, int]
type Source = Callable[[WorkspaceObjects], int]


@dataclass(frozen=True)
class Call:
    query: Mapping[str, str] = field(default_factory=dict)
    body: Any = None
    content_type: str = "application/json"


@dataclass(frozen=True)
class Outcome:
    status: int
    code: str | None = None
    # A projection of the body and the value it must take, read from workspace B.
    shows: Callable[[Any], object] | None = None
    of: Callable[[WorkspaceObjects], object] | None = None
    # The exact rows of B a write changes.
    changes: Callable[[WorkspaceObjects], frozenset[tuple[str, str]]] | None = None
    # A read of B's rows after the request and the value it must take.
    stored: Callable[[WorkspaceObjects], object] | None = None
    stored_as: Callable[[WorkspaceObjects], object] | None = None


type Outcomes = Mapping[Actor, Outcome]


def every(outcome: Outcome) -> Outcomes:
    return dict.fromkeys(ACTORS, outcome)


@dataclass(frozen=True)
class Form:
    slots: Mapping[str, Source]
    build: Callable[[WorkspacePair, Values], Call]
    positive: Outcomes
    # When a path names something the workspace does not hold, and when only an input does.
    absent: Outcomes
    unknown: Mapping[str, Outcomes]
    name: str = "request"

    def refused(self, foreign: frozenset[str]) -> Outcomes:
        if any(slot.startswith("path:") for slot in foreign):
            return self.absent
        (outcomes,) = {tuple(self.unknown[slot].items()) for slot in foreign}
        return dict(outcomes)


@dataclass(frozen=True)
class IsolationCase:
    forms: tuple[Form, ...]
    reason: str = ""


def tenant(objects: WorkspaceObjects) -> int:
    return objects.tenant_id


def region(objects: WorkspaceObjects) -> int:
    return objects.region_id


def plant(objects: WorkspaceObjects) -> int:
    return objects.plant.pk


def no_input(_pair: WorkspacePair, _values: Values) -> Call:
    return Call()


def empty_body(_pair: WorkspacePair, _values: Values) -> Call:
    return Call(body={})


def listing(of: Callable[[WorkspaceObjects], set[int]], key: str | None = None) -> Outcome:
    """Exactly B's rows, each once, and the count a page reports; `key` names an unpaged list."""

    def shown(body: Any) -> object:
        if key is not None:
            rows = sorted(row["id"] for row in body[key])
            return len(rows), rows
        return body["count"], sorted(row["id"] for row in body["results"])

    def expected(objects: WorkspaceObjects) -> object:
        rows = sorted(of(objects))
        return len(rows), rows

    return Outcome(200, shows=shown, of=expected)


type MeasuredDays = dict[str, tuple[object, set[object]]]


def _by_day(
    totals: Iterable[tuple[str, object]], hours: Iterable[tuple[str, object]]
) -> MeasuredDays:
    days: MeasuredDays = {day: (total, set()) for day, total in totals}
    for day, measured in hours:
        days.setdefault(day, ("no daily row", set()))[1].add(measured)
    return days


def _measured_in_report(body: Any) -> MeasuredDays:
    return _by_day(
        ((day["date"], day["measured_energy_mwh"]) for day in body["days"]),
        (
            (day["date"], hour["measured_energy_mwh"])
            for day in body["days"]
            for hour in day["hours"]
        ),
    )


def _measured_in_workbook(workbook: Any) -> MeasuredDays:
    daily, hourly = workbook["sheets"]
    return _by_day(
        ((row[0].date().isoformat(), row[1]) for row in daily[1:]),
        ((row[0].date().isoformat(), row[2]) for row in hourly[1:]),
    )


def _metered_days(objects: WorkspaceObjects) -> MeasuredDays:
    hourly = objects.hourly_meter_mwh
    # The meter records every hour of the metered day and nothing on the next.
    return {
        local_day(METERED_DAY).isoformat(): (24 * hourly, {hourly}),
        local_day(METERED_DAY + 1).isoformat(): (None, set()),
    }


def metered(shows: Callable[[Any], MeasuredDays]) -> Outcome:
    return Outcome(200, shows=shows, of=_metered_days)


NOT_FOUND = Outcome(404, "not_found")
OK = Outcome(200)
CREATED = Outcome(201)
NO_CONTENT = Outcome(204)
EMPTY_PAGE = listing(lambda _objects: set())


def _review_fingerprint(objects: WorkspaceObjects) -> str:
    detail = request_detail(Member(objects.screens.admin), objects.tenant_id, objects.proposal.pk)
    return str(detail["review_fingerprint"])


def _hour(start: datetime) -> dict[str, str]:
    return {"starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=1)).isoformat()}


def _observation_hour(objects: WorkspaceObjects) -> dict[str, str]:
    return {
        "starts_at": objects.observation.starts_at.isoformat(),
        "ends_at": objects.observation.ends_at.isoformat(),
    }


def _production_changes(pair: WorkspacePair, values: Values) -> list[dict[str, Any]]:
    return [
        _hour(NOW - timedelta(hours=10))
        | {"expected_revision_id": None, "action": "set", "energy": 4},
        _observation_hour(pair.b)
        | {
            "expected_revision_id": values["body:/changes/*/expected_revision_id"],
            "action": "set",
            "energy": 5,
        },
    ]


def _outage_values(title: str, start: datetime, end: datetime | None) -> dict[str, Any]:
    return {
        "kind": "inverter",
        "title": title,
        "notes": "",
        "starts_at": start.isoformat(),
        "ends_at": None if end is None else end.isoformat(),
        "effect": "unknown",
    }


ADDRESS_MEMBERSHIP = "body:/address_roles/*/memberships/*"
MEMBER_MEMBERSHIP = "body:/member_roles/*/memberships/*"


def viewer_membership(objects: WorkspaceObjects) -> int:
    return objects.viewer_membership.pk


def _memberships_shown(body: Any) -> set[tuple[str, tuple[int, ...]]]:
    addresses = body["addresses"]
    return {
        (row["address"], tuple(row["memberships"]))
        for row in (*addresses["members"], *addresses["added"])
    }


def _memberships_of_addresses(objects: WorkspaceObjects) -> set[tuple[str, tuple[int, ...]]]:
    return {
        (objects.screens.admin.email, (objects.administrator_membership.pk,)),
        (objects.screens.viewer.email, (objects.viewer_membership.pk,)),
        (address(DISTRIBUTION, ""), ()),
    }


def _memberships_shown_to_administrators(
    stored: Callable[[WorkspaceObjects], object] | None = None,
    stored_as: Callable[[WorkspaceObjects], object] | None = None,
) -> Outcomes:
    """Each address shows its own members' memberships; viewers see no address."""
    shown = Outcome(
        200,
        shows=_memberships_shown,
        of=_memberships_of_addresses,
        stored=stored,
        stored_as=stored_as,
    )
    return {
        **every(shown),
        "viewer": Outcome(200, shows=lambda body: body["addresses"], of=lambda _objects: None),
    }


MEMBERSHIPS_SHOWN = _memberships_shown_to_administrators()
type AddressChoices = dict[str, tuple[str, list[int], list[int]]]


def _address_choices(objects: WorkspaceObjects) -> AddressChoices:
    rows = ReminderRecipient.objects.filter(schedule__region_id=objects.region_id)
    return {
        row.address: (
            row.role,
            row.role_members,
            sorted(tie.membership_id for tie in row.ties.all()),
        )
        for row in rows.prefetch_related("ties")
    }


def _addresses_chosen(objects: WorkspaceObjects) -> AddressChoices:
    viewer = objects.viewer_membership.pk
    return {
        address(DISTRIBUTION, ""): ("cc", [], []),
        objects.screens.viewer.email: ("cc", [viewer], [viewer]),
    }


def _member_choices(objects: WorkspaceObjects) -> dict[int, str]:
    rows = ReminderMemberRole.objects.filter(schedule__region_id=objects.region_id)
    return dict(rows.values_list("membership_id", "role"))


def _members_chosen(objects: WorkspaceObjects) -> dict[int, str]:
    return {objects.administrator_membership.pk: "bcc", objects.viewer_membership.pk: "cc"}


def _entry(email: str, memberships: list[int], role: str = "cc") -> dict[str, Any]:
    return {"address": email, "role": role, "memberships": memberships}


def _schedule(pair: WorkspacePair) -> dict[str, Any]:
    b = pair.b
    schedule = (
        pair.clients["administrator"]
        .get(f"/api/tenants/{b.tenant_id}/regions/{b.region_id}/reminders/")
        .json()
    )
    return {
        "enabled": schedule["enabled"],
        "include_workspace_members": schedule["include_workspace_members"],
        "language": schedule["language"],
        "hide_recipients": schedule["hide_recipients"],
        "recipients": schedule["addresses"]["recipients"],
        "times": schedule["times"],
        "expected_revision": schedule["revision"],
        "expected_member_set": schedule["member_set"],
    }


# Each list slot is the second membership of the second entry, after valid ones of B's.
def _address_roles(pair: WorkspacePair, values: Values) -> Call:
    schedule = _schedule(pair)
    viewer = pair.b.screens.viewer.email
    return Call(
        body=schedule
        | {
            "recipients": [*schedule["recipients"], viewer],
            "address_roles": [
                _entry(address(DISTRIBUTION, ""), []),
                _entry(viewer, [pair.b.viewer_membership.pk, values[ADDRESS_MEMBERSHIP]]),
            ],
        }
    )


def _member_roles(pair: WorkspacePair, values: Values) -> Call:
    b = pair.b
    return Call(
        body=_schedule(pair)
        | {
            "member_roles": [
                _entry(b.screens.admin.email, [b.administrator_membership.pk], "bcc"),
                _entry(b.screens.viewer.email, [b.viewer_membership.pk, values[MEMBER_MEMBERSHIP]]),
            ]
        }
    )


def _disclosed(
    build: Callable[[WorkspacePair, Values], Call],
) -> Callable[[WorkspacePair, Values], Call]:
    """A saved change carries the disclosure its preview showed the administrator."""

    def disclosed(pair: WorkspacePair, values: Values) -> Call:
        call = build(pair, values)
        b = pair.b
        preview = pair.clients["administrator"].post(
            f"/api/tenants/{b.tenant_id}/regions/{b.region_id}/reminders/preview/",
            call.body,
            content_type="application/json",
        )
        if preview.status_code != 200:
            return call
        return Call(body=call.body | {"disclosure": preview.json()["disclosure"]})

    return disclosed


def reminder_forms(*, saved: bool) -> IsolationCase:
    def built(
        build: Callable[[WorkspacePair, Values], Call],
    ) -> Callable[[WorkspacePair, Values], Call]:
        return _disclosed(build) if saved else build

    def shown(
        stored: Callable[[WorkspaceObjects], object],
        stored_as: Callable[[WorkspaceObjects], object],
    ) -> Outcomes:
        if saved:
            return _memberships_shown_to_administrators(stored, stored_as)
        return MEMBERSHIPS_SHOWN

    changed = Outcome(409, "reminder_schedule_changed")
    return IsolationCase(
        (
            form(
                {**region_slots(region), ADDRESS_MEMBERSHIP: viewer_membership},
                built(_address_roles),
                shown(_address_choices, _addresses_chosen),
                unknown=changed,
                name="address",
            ),
            form(
                {**region_slots(region), MEMBER_MEMBERSHIP: viewer_membership},
                built(_member_roles),
                shown(_member_choices, _members_chosen),
                unknown=changed,
                name="member",
            ),
        )
    )


TENANT_SLOTS: Mapping[str, Source] = {"path:tenant_id": tenant}
PLANT_SLOTS: Mapping[str, Source] = {
    "path:tenant_id": tenant,
    "path:region_id": region,
    "path:plant_id": plant,
}


IMPORT_SLOTS = {**PLANT_SLOTS, "path:job_id": lambda objects: objects.import_job.pk}


def production_import_bytes() -> bytes:
    return b"Start,End,MW\n2026-11-01 11:00,2026-11-01 12:00,30\n"


def _production_file(_pair: WorkspacePair, _values: Values) -> Call:
    return Call(
        body=encode_multipart(
            BOUNDARY, {"file": SimpleUploadedFile("file.csv", production_import_bytes())}
        ),
        content_type=MULTIPART_CONTENT,
    )


def region_slots(source: Source) -> Mapping[str, Source]:
    return {"path:tenant_id": tenant, "path:region_id": source}


def body(build: Callable[[WorkspacePair, Values], Any]) -> Callable[[WorkspacePair, Values], Call]:
    return lambda pair, values: Call(body=build(pair, values))


def query(
    build: Callable[[WorkspacePair, Values], Mapping[str, str]],
) -> Callable[[WorkspacePair, Values], Call]:
    return lambda pair, values: Call(query=build(pair, values))


def _outcomes(outcome: Outcome | Outcomes) -> Outcomes:
    return every(outcome) if isinstance(outcome, Outcome) else outcome


def form(
    slots: Mapping[str, Source],
    build: Callable[[WorkspacePair, Values], Call],
    positive: Outcome | Outcomes = OK,
    absent: Outcome | Outcomes = NOT_FOUND,
    unknown: Outcome | Outcomes | None = None,
    name: str = "request",
    by_input: Mapping[str, Outcome | Outcomes] | None = None,
) -> Form:
    default = _outcomes(absent if unknown is None else unknown)
    inputs = {} if by_input is None else by_input
    return Form(
        slots,
        build,
        _outcomes(positive),
        _outcomes(absent),
        {slot: _outcomes(inputs[slot]) if slot in inputs else default for slot in slots},
        name,
    )


def read(
    slots: Mapping[str, Source],
    positive: Outcome | Outcomes = OK,
    absent: Outcome | Outcomes = NOT_FOUND,
    build: Callable[[WorkspacePair, Values], Call] = no_input,
    unknown: Outcome | Outcomes | None = None,
    by_input: Mapping[str, Outcome | Outcomes] | None = None,
) -> IsolationCase:
    return IsolationCase((form(slots, build, positive, absent, unknown, by_input=by_input),))


def write(
    slots: Mapping[str, Source],
    build: Callable[[WorkspacePair, Values], Call],
    positive: Outcome | Outcomes = OK,
    absent: Outcome | Outcomes = NOT_FOUND,
    unknown: Outcome | Outcomes | None = None,
    by_input: Mapping[str, Outcome | Outcomes] | None = None,
) -> IsolationCase:
    return IsolationCase((form(slots, build, positive, absent, unknown, by_input=by_input),))


def unscoped(
    reason: str, outcomes: Outcomes, build: Callable[[WorkspacePair, Values], Call]
) -> IsolationCase:
    return IsolationCase((form({}, build, outcomes, outcomes),), reason)


def _incident_request(
    pair: WorkspacePair, values: Values, action: str, key: str, **fields: Any
) -> Any:
    incident = PlantIncident.objects.get(pk=pair.b.incident.pk)
    return {
        "action": action,
        "idempotency_key": key,
        "reason": "Checked on site",
        "incident_id": values["body:/incident_id"],
        "expected_revision": incident.revision,
        **fields,
    }


def _plant_parameters(objects: WorkspaceObjects, name: str) -> dict[str, Any]:
    configuration = Plant.objects.get(pk=objects.plant.pk).current_configuration
    assert configuration is not None
    return {
        "name": name,
        "production_start": configuration.production_start.isoformat(),
    }


NEW_PLANT = {
    "name": "New plant",
    "mount_card": "tracker",
    "licence_choice": "licensed",
    "seller": "self",
    "dc_capacity_mw": 10,
    "permitted_power_mw": 10,
    "production_start": "2026-10-01",
    "site_equipment": "none",
}
CHANGE_REQUESTS = TENANT + "change-requests/"
INVITATIONS = TENANT + "invitations/"
CANDIDATE = PLANT + "outage-candidates/<int:candidate_id>/"
OUTAGE = PLANT + "outages/<int:incident_id>/"
REQUEST_SLOTS: Mapping[str, Source] = {
    **TENANT_SLOTS,
    "path:request_id": lambda objects: objects.proposal.pk,
}
DECIDED_SLOTS: Mapping[str, Source] = {
    **TENANT_SLOTS,
    "path:request_id": lambda objects: objects.screens.decided.pk,
}
INVITATION_SLOTS: Mapping[str, Source] = {
    **TENANT_SLOTS,
    "path:invitation_id": lambda objects: objects.screens.invitation.pk,
}
CANDIDATE_SLOTS: Mapping[str, Source] = {
    **PLANT_SLOTS,
    "path:candidate_id": lambda objects: objects.screens.candidate.pk,
}
INCIDENT_SLOTS: Mapping[str, Source] = {
    **PLANT_SLOTS,
    "path:incident_id": lambda objects: objects.incident.pk,
}
INVITATION_UNAVAILABLE = Outcome(400, "invitation_unavailable")
INVALID = Outcome(400, "invalid_request")
NO_VISIT = Outcome(403, "support_ended")
REVISION_CHANGED = Outcome(409, "production_revision_changed")
# A workspace administrator changes records directly; only other members propose a change.
ADMIN_EDITS_DIRECTLY: Outcomes = {
    "administrator": Outcome(403, "admin_edits_directly"),
    "viewer": NOT_FOUND,
    "visit": NOT_FOUND,
}
REVISION_CHANGED_FOR_PROPOSALS: Outcomes = {
    **ADMIN_EDITS_DIRECTLY,
    "viewer": REVISION_CHANGED,
    "visit": REVISION_CHANGED,
}
PROPOSED: Outcomes = {**ADMIN_EDITS_DIRECTLY, "viewer": CREATED, "visit": CREATED}
PERIOD = {
    "start_date": local_day(METERED_DAY).isoformat(),
    "end_date": local_day(METERED_DAY + 1).isoformat(),
}
# B's last capacity row as the positive correction leaves it.
CORRECTED_ROW = Row(ROWS[-1].entry, ROWS[-1].first_day, 76, 95, 12)


def _candidate_revision(objects: WorkspaceObjects) -> int:
    return int(
        objects.screens.candidate.__class__.objects.values_list("revision", flat=True).get(
            pk=objects.screens.candidate.pk
        )
    )


def _incident_revision(objects: WorkspaceObjects) -> int:
    return PlantIncident.objects.values_list("revision", flat=True).get(pk=objects.incident.pk)


CASES: Mapping[tuple[str, str], IsolationCase] = {
    ("api/csp-reports/", "POST"): unscoped(
        "A browser's report about this page; it names no account or workspace.",
        every(NO_CONTENT),
        lambda _pair, _values: Call(
            body={"csp-report": {"effective-directive": "img-src"}},
            content_type="application/csp-report",
        ),
    ),
    ("api/session/", "GET"): unscoped("The caller's own session.", every(OK), no_input),
    ("api/session/language/", "POST"): unscoped(
        "The caller's own language.", every(OK), body(lambda _pair, _values: {"language": "en"})
    ),
    ("api/session/support/end/", "POST"): unscoped(
        "Ends the caller's own visit, bound to its session.", every(NO_CONTENT), empty_body
    ),
    ("api/session/support/editing/", "POST"): unscoped(
        "Switches the caller's own visit, bound to its session.",
        {"administrator": NO_VISIT, "viewer": NO_VISIT, "visit": OK},
        body(lambda _pair, _values: {"editing": True}),
    ),
    ("api/tenants/", "GET"): unscoped(
        "Lists the caller's own workspaces.",
        every(listing(lambda objects: {objects.tenant_id})),
        no_input,
    ),
    ("api/invitations/accept/", "POST"): unscoped(
        "The token is a capability for its bearer: tests/test_invitation_acceptance.py.",
        every(INVITATION_UNAVAILABLE),
        body(lambda _pair, _values: {"token": "unknown-invitation"}),
    ),
    ("api/invitations/preview/", "POST"): unscoped(
        "The token is a capability for its bearer: tests/test_invitation_preview.py.",
        every(INVITATION_UNAVAILABLE),
        body(lambda _pair, _values: {"token": "unknown-invitation"}),
    ),
    (CHANGE_REQUESTS, "GET"): read(
        {**TENANT_SLOTS, "query:plant_id": plant},
        listing(lambda objects: {objects.proposal.pk}),
        build=query(
            lambda _pair, values: {"scope": "pending", "plant_id": str(values["query:plant_id"])}
        ),
        unknown=EMPTY_PAGE,
    ),
    (CHANGE_REQUESTS + "<int:request_id>/", "GET"): read(
        REQUEST_SLOTS,
        Outcome(200, shows=lambda body: body["id"], of=lambda objects: objects.proposal.pk),
    ),
    (CHANGE_REQUESTS + "<int:request_id>/approve/", "POST"): write(
        REQUEST_SLOTS,
        body(lambda pair, _values: {"review_fingerprint": _review_fingerprint(pair.b)}),
    ),
    (CHANGE_REQUESTS + "<int:request_id>/reject/", "POST"): write(
        REQUEST_SLOTS, body(lambda _pair, _values: {"reason": "Checked against the meter"})
    ),
    (CHANGE_REQUESTS + "<int:request_id>/seen/", "POST"): write(DECIDED_SLOTS, empty_body),
    (CHANGE_REQUESTS + "seen/", "POST"): write(
        TENANT_SLOTS,
        empty_body,
        Outcome(
            200,
            shows=lambda body: body["marked"],
            of=lambda _objects: 1,
            changes=lambda objects: frozenset(
                {(ChangeRequest._meta.db_table, str(objects.screens.decided.pk))}
            ),
            stored=lambda objects: ChangeRequest.objects.filter(
                pk=objects.screens.decided.pk, outcome_seen_at__isnull=False
            ).exists(),
            stored_as=lambda _objects: True,
        ),
        OK,
    ),
    (CHANGE_REQUESTS + "<int:request_id>/withdraw/", "POST"): write(REQUEST_SLOTS, empty_body),
    (INVITATIONS, "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.screens.invitation.pk}, "invitations"),
    ),
    (INVITATIONS, "POST"): write(
        TENANT_SLOTS,
        body(lambda _pair, _values: {"email": "new-maintainer@example.test"}),
        CREATED,
    ),
    (INVITATIONS + "<int:invitation_id>/", "DELETE"): write(
        INVITATION_SLOTS, no_input, NO_CONTENT, INVITATION_UNAVAILABLE
    ),
    (INVITATIONS + "<int:invitation_id>/resend/", "POST"): write(
        INVITATION_SLOTS, no_input, CREATED, INVITATION_UNAVAILABLE
    ),
    (TENANT + "members/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.screens.admin.pk, objects.screens.viewer.pk}, "members"),
    ),
    (TENANT + "market-participant/", "GET"): read(
        TENANT_SLOTS,
        Outcome(
            200,
            shows=lambda body: body["organization_id"],
            of=lambda objects: str(objects.participant.organization_id),
        ),
    ),
    (TENANT + "market-participant/", "PUT"): write(
        TENANT_SLOTS,
        body(
            lambda pair, _values: {
                "expected_revision": MarketParticipant.objects.get(
                    tenant_id=pair.b.tenant_id
                ).revision,
                "organization_id": "9202",
                "name": "Updated Workspace Energy Co",
            }
        ),
    ),
    (TENANT + "market-participant/balance-groups/", "POST"): IsolationCase(
        (
            form(
                {
                    **TENANT_SLOTS,
                    "body:/membership_id": lambda objects: objects.balance_group.pk,
                },
                body(
                    lambda pair, values: {
                        "operation": "correct",
                        "expected_revision": MarketParticipant.objects.get(
                            tenant_id=pair.b.tenant_id
                        ).revision,
                        "membership_id": values["body:/membership_id"],
                        "starts_on": "2026-01-01",
                        "ends_before": "2026-07-01",
                        "group_name": "Updated Group",
                    }
                ),
                unknown=INVALID,
                name="correct",
            ),
            form(
                {
                    **TENANT_SLOTS,
                    "body:/membership_id": lambda objects: objects.balance_group.pk,
                },
                body(
                    lambda pair, values: {
                        "operation": "revoke",
                        "expected_revision": MarketParticipant.objects.get(
                            tenant_id=pair.b.tenant_id
                        ).revision,
                        "membership_id": values["body:/membership_id"],
                    }
                ),
                unknown=INVALID,
                name="revoke",
            ),
        )
    ),
    (TENANT + "members/<int:user_id>/", "DELETE"): write(
        {**TENANT_SLOTS, "path:user_id": lambda objects: objects.screens.viewer.pk},
        no_input,
        NO_CONTENT,
        NO_CONTENT,
    ),
    (TENANT + "sites/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: objects.region_ids() - {objects.screens.trash.pk}),
    ),
    (TENANT + "sites/", "POST"): write(
        TENANT_SLOTS,
        body(lambda _pair, _values: NEW_PLANT | {"latitude": 38.5, "longitude": 31.0}),
        CREATED,
    ),
    (TENANT + "sites/location-check/", "POST"): IsolationCase(
        (
            form(
                TENANT_SLOTS,
                body(lambda _pair, _values: {"latitude": 38.7, "longitude": 31.2}),
                NO_CONTENT,
                name="unused point",
            ),
            form(
                TENANT_SLOTS,
                body(
                    lambda _pair, _values: {
                        "latitude": A_ONLY_POINT[0],
                        "longitude": A_ONLY_POINT[1],
                    }
                ),
                NO_CONTENT,
                name="point of another workspace",
            ),
        )
    ),
    (TENANT + "sites/preview/", "POST"): IsolationCase(
        (
            form(
                TENANT_SLOTS,
                body(lambda _pair, _values: NEW_PLANT | {"latitude": 38.7, "longitude": 31.2}),
                OK,
                name="unused point",
            ),
            form(
                TENANT_SLOTS,
                body(
                    lambda _pair, _values: (
                        NEW_PLANT
                        | {
                            "latitude": A_ONLY_POINT[0],
                            "longitude": A_ONLY_POINT[1],
                        }
                    )
                ),
                OK,
                name="point of another workspace",
            ),
        )
    ),
    (TENANT + "trash/regions/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.screens.trash.pk}),
    ),
    (REGION, "DELETE"): write(
        region_slots(lambda objects: objects.rejected.pk), no_input, NO_CONTENT
    ),
    (REGION + "location-change-requests/", "GET"): read(
        region_slots(region),
        listing(lambda objects: {objects.screens.location.pk}),
    ),
    (REGION + "location-change-requests/", "POST"): write(
        region_slots(region),
        body(
            lambda pair, _values: {
                "expected_revision": Region.objects.get(pk=pair.b.region_id).revision,
                "latitude": 39.3,
                "longitude": 32.6,
                "reason": "Measured on site",
            }
        ),
        CREATED,
    ),
    (REGION + "location-change-requests/<int:request_id>/withdraw/", "POST"): write(
        {
            **region_slots(lambda objects: objects.screens.second.region_id),
            "path:request_id": lambda objects: objects.location_change.pk,
        },
        empty_body,
    ),
    (REGION + "plants/", "GET"): read(
        region_slots(region),
        listing(lambda objects: {objects.plant.pk}),
    ),
    (REGION + "plants/", "POST"): write(
        region_slots(lambda objects: objects.rejected.pk),
        body(lambda _pair, _values: NEW_PLANT),
        CREATED,
    ),
    (REGION + "reminders/", "GET"): read(region_slots(region), MEMBERSHIPS_SHOWN),
    (REGION + "reminders/", "PUT"): reminder_forms(saved=True),
    (REGION + "reminders/preview/", "POST"): reminder_forms(saved=False),
    (REGION + "restore/", "POST"): write(
        region_slots(lambda objects: objects.screens.trash.pk), empty_body
    ),
    (REGION + "resubmit/", "POST"): write(
        region_slots(lambda objects: objects.rejected.pk),
        body(
            lambda pair, _values: {
                "expected_revision": Region.objects.get(pk=pair.b.rejected.pk).revision
            }
        ),
    ),
    (PLANT, "PUT"): write(
        PLANT_SLOTS,
        body(
            lambda pair, _values: (
                _plant_parameters(pair.b, "Renamed plant")
                | {"expected_revision": Plant.objects.get(pk=pair.b.plant.pk).parameters_revision}
            )
        ),
    ),
    (PLANT + "code/", "GET"): read(PLANT_SLOTS),
    (PLANT + "code/", "POST"): write(
        {**PLANT_SLOTS, "body:/proposal_id": lambda objects: objects.code_proposal.pk},
        body(
            lambda pair, values: {
                "operation": "withdraw",
                "proposal_id": values["body:/proposal_id"],
                "expected_version": workspace_code_state(pair.b.plant).version,
            }
        ),
    ),
    (PLANT + "capacity/", "POST"): IsolationCase(
        (
            form(
                {
                    **PLANT_SLOTS,
                    "body:/revision": lambda objects: objects.capacity_revision,
                    "body:/entry": lambda objects: objects.last_capacity_entry,
                },
                body(
                    lambda _pair, values: {
                        "operation": "correct",
                        "revision": values["body:/revision"],
                        "entry": values["body:/entry"],
                        "first_day": CORRECTED_ROW.first_day.isoformat(),
                        "dc_capacity_mw": CORRECTED_ROW.dc_capacity_mw,
                        "export_limit_mw": CORRECTED_ROW.export_limit_mw,
                        "inverter_station_count": CORRECTED_ROW.inverter_station_count,
                    }
                ),
                Outcome(
                    200,
                    stored=lambda objects: tuple(
                        (
                            row.entry,
                            row.first_day,
                            row.export_limit_mw,
                            row.dc_capacity_mw,
                            row.inverter_station_count,
                        )
                        for row in capacity_rows(capacity_of(objects.plant))
                    ),
                    stored_as=lambda _objects: tuple(
                        (
                            row.entry,
                            row.first_day,
                            row.export_limit_mw,
                            row.dc_capacity_mw,
                            row.inverter_station_count,
                        )
                        for row in (*ROWS[:-1], CORRECTED_ROW)
                    ),
                ),
                unknown=INVALID,
                name="correct",
            ),
            form(
                {
                    **PLANT_SLOTS,
                    "body:/revision": lambda objects: objects.capacity_revision,
                    "body:/entry": lambda objects: objects.last_capacity_entry,
                },
                body(
                    lambda _pair, values: {
                        "operation": "delete",
                        "revision": values["body:/revision"],
                        "entry": values["body:/entry"],
                    }
                ),
                unknown=INVALID,
                name="delete",
            ),
        )
    ),
    (PLANT + "change-requests/incidents/", "POST"): IsolationCase(
        (
            form(
                {**PLANT_SLOTS, "body:/incident_id": lambda objects: objects.screens.outage.pk},
                body(
                    lambda pair, values: (
                        _incident_request(
                            pair, values, "update", str(pair.a.proposal.idempotency_key)
                        )
                        | {
                            "expected_revision": PlantIncident.objects.get(
                                pk=pair.b.screens.outage.pk
                            ).revision,
                            "values": _outage_values(
                                "Inverter isolated longer",
                                NOW - timedelta(hours=4),
                                NOW - timedelta(hours=3),
                            ),
                        }
                    )
                ),
                PROPOSED,
                ADMIN_EDITS_DIRECTLY,
                name="edit",
            ),
            form(
                {**PLANT_SLOTS, "body:/incident_id": lambda objects: objects.incident.pk},
                body(
                    lambda pair, values: _incident_request(
                        pair,
                        values,
                        "resolve",
                        str(uuid4()),
                        ends_at=(NOW - timedelta(hours=1)).isoformat(),
                    )
                ),
                PROPOSED,
                ADMIN_EDITS_DIRECTLY,
                name="finish",
            ),
        )
    ),
    (PLANT + "change-requests/production/", "POST"): write(
        {
            **PLANT_SLOTS,
            "body:/configuration_id": lambda objects: objects.configuration_id,
            "body:/changes/*/expected_revision_id": lambda objects: objects.observation.pk,
        },
        body(
            lambda pair, values: {
                "configuration_id": values["body:/configuration_id"],
                "unit": "MWh",
                "changes": _production_changes(pair, values),
                "idempotency_key": str(pair.a.proposal.idempotency_key),
                "reason": "Corrected meter reading",
            }
        ),
        PROPOSED,
        ADMIN_EDITS_DIRECTLY,
        by_input={"body:/changes/*/expected_revision_id": REVISION_CHANGED_FOR_PROPOSALS},
    ),
    (PLANT + "days/", "GET"): read(PLANT_SLOTS),
    (PLANT + "forecast/", "GET"): read(
        {**PLANT_SLOTS, "query:forecast_id": lambda objects: objects.issue.pk},
        Outcome(
            200,
            shows=lambda body: body["selection"]["forecast_id"],
            of=lambda objects: objects.issue.pk,
        ),
        build=query(
            lambda pair, values: {
                "date": local_day(1).isoformat(),
                "forecast_id": str(values["query:forecast_id"]),
            }
        ),
        unknown=INVALID,
    ),
    (PLANT + "outage-candidates/", "GET"): read(
        PLANT_SLOTS,
        listing(lambda objects: {objects.screens.candidate.pk}),
    ),
    (CANDIDATE + "confirm/", "POST"): write(
        CANDIDATE_SLOTS,
        body(
            lambda pair, _values: (
                _outage_values("Confirmed stop", NOW - timedelta(hours=5), NOW - timedelta(hours=4))
                | {"expected_revision": _candidate_revision(pair.b)}
            )
        ),
    ),
    (CANDIDATE + "link/", "POST"): write(
        {**CANDIDATE_SLOTS, "body:/incident_id": lambda objects: objects.screens.outage.pk},
        body(
            lambda pair, values: {
                "expected_revision": _candidate_revision(pair.b),
                "incident_id": values["body:/incident_id"],
            }
        ),
    ),
    (CANDIDATE + "reject/", "POST"): write(
        CANDIDATE_SLOTS,
        body(
            lambda pair, _values: {
                "expected_revision": _candidate_revision(pair.b),
                "reason": "Planned maintenance",
            }
        ),
    ),
    (PLANT + "outages/", "GET"): read(
        PLANT_SLOTS,
        listing(lambda objects: {objects.screens.outage.pk, objects.incident.pk}),
    ),
    (PLANT + "outages/", "POST"): write(
        PLANT_SLOTS,
        body(
            lambda pair, _values: (
                _outage_values(
                    "Recorded stop", NOW - timedelta(days=30), NOW - timedelta(days=30, hours=-1)
                )
                | {"idempotency_key": str(pair.a.incident.idempotency_key)}
            )
        ),
        CREATED,
    ),
    (OUTAGE, "PUT"): write(
        INCIDENT_SLOTS,
        body(
            lambda pair, _values: (
                _outage_values("Inverter still isolated", NOW - timedelta(hours=2), None)
                | {"expected_revision": _incident_revision(pair.b)}
            )
        ),
    ),
    (OUTAGE + "cancel/", "POST"): write(
        INCIDENT_SLOTS,
        body(lambda pair, _values: {"expected_revision": _incident_revision(pair.b)}),
    ),
    (OUTAGE + "resolve/", "POST"): write(
        INCIDENT_SLOTS,
        body(
            lambda pair, _values: {
                "expected_revision": _incident_revision(pair.b),
                "ends_at": (NOW - timedelta(hours=1)).isoformat(),
            }
        ),
    ),
    (PLANT + "performance/", "GET"): read(
        PLANT_SLOTS, metered(_measured_in_report), build=query(lambda _pair, _values: PERIOD)
    ),
    (PLANT + "performance/export/", "GET"): read(
        PLANT_SLOTS, metered(_measured_in_workbook), build=query(lambda _pair, _values: PERIOD)
    ),
    (PLANT + "production-plan/", "POST"): write(
        PLANT_SLOTS,
        body(
            lambda _pair, _values: {
                "plans": [
                    {
                        "target_date": "2026-11-08",
                        "decision_at": "2026-11-07T10:00:00+00:00",
                        "measurement_basis": "net_export",
                        "source_version": "Company plan",
                        "hours": [{"starts_at": "2026-11-08T09:00:00+00:00", "energy_mwh": 1}],
                    }
                ]
            }
        ),
    ),
    (PLANT + "production-source/", "GET"): read(PLANT_SLOTS),
    (PLANT + "production/", "GET"): read(PLANT_SLOTS, build=query(lambda _pair, _values: PERIOD)),
    (PLANT + "production/changes/", "POST"): write(
        {
            **PLANT_SLOTS,
            "body:/configuration_id": lambda objects: objects.configuration_id,
            "body:/changes/*/expected_revision_id": lambda objects: objects.observation.pk,
        },
        body(
            lambda pair, values: {
                "configuration_id": values["body:/configuration_id"],
                "unit": "MWh",
                "changes": _production_changes(pair, values),
            }
        ),
        by_input={
            "body:/configuration_id": NOT_FOUND,
            "body:/changes/*/expected_revision_id": REVISION_CHANGED,
        },
    ),
    (PLANT + "production/changes/preview/", "POST"): write(
        {
            **PLANT_SLOTS,
            "body:/configuration_id": lambda objects: objects.configuration_id,
            "body:/changes/*/expected_revision_id": lambda objects: objects.observation.pk,
        },
        body(
            lambda pair, values: {
                "configuration_id": values["body:/configuration_id"],
                "unit": "MWh",
                "changes": _production_changes(pair, values),
            }
        ),
        by_input={
            "body:/configuration_id": NOT_FOUND,
            "body:/changes/*/expected_revision_id": REVISION_CHANGED,
        },
    ),
    (PLANT + "production/imports/", "GET"): read(PLANT_SLOTS),
    (PLANT + "production/imports/", "POST"): write(PLANT_SLOTS, _production_file),
    (PLANT + "production/imports/<int:job_id>/", "GET"): read(IMPORT_SLOTS),
    (PLANT + "production/imports/<int:job_id>/refused.csv", "GET"): read(IMPORT_SLOTS),
    (PLANT + "production/imports/<int:job_id>/answers/", "POST"): write(
        IMPORT_SLOTS, body(lambda _pair, _values: {"review_version": 1, "unit": "MW"})
    ),
    (PLANT + "production/imports/<int:job_id>/confirm/", "POST"): write(
        IMPORT_SLOTS, body(lambda _pair, _values: {"review_version": 1})
    ),
    (PLANT + "production/imports/<int:job_id>/cancel/", "POST"): write(IMPORT_SLOTS, empty_body),
    (PLANT + "regime/", "POST"): IsolationCase(
        (
            form(
                {
                    **PLANT_SLOTS,
                    "body:/revision": lambda objects: objects.regime_revision,
                    "body:/entry": lambda objects: objects.last_regime_entry,
                },
                body(
                    lambda _pair, values: {
                        "operation": "correct",
                        "revision": values["body:/revision"],
                        "entry": values["body:/entry"],
                        "first_day": "2026-12-01",
                        "licence_kind": "licensed",
                        "seller": "other",
                        "seller_other": "Bilateral buyer",
                    }
                ),
                unknown=INVALID,
                name="correct",
            ),
            form(
                {
                    **PLANT_SLOTS,
                    "body:/revision": lambda objects: objects.regime_revision,
                    "body:/entry": lambda objects: objects.last_regime_entry,
                },
                body(
                    lambda _pair, values: {
                        "operation": "delete",
                        "revision": values["body:/revision"],
                        "entry": values["body:/entry"],
                    }
                ),
                unknown=INVALID,
                name="delete",
            ),
        )
    ),
}

PAGE = "A page of the caller's own listing."
VERSION = "The version the caller last read of what the path names; a stale one is refused."
TEXT = "Free text the caller writes."
TIME = "A day, a time or a resolution."
KEY = (
    "Replay is matched within the proposer's membership or the path's plant; a positive reuses A's."
)
MARKET_CODE = "A public market code; nothing holds it once across workspaces."
ADDRESS = "An e-mail address; members are matched within the path's workspace only."
INVITEE = (
    "An e-mail address; members are matched within the path's workspace, while an address's"
    " recent-invitation budget is shared by every workspace: tests/test_invitation_limits.py."
)
AMOUNT = "An amount, a count or a currency code."
STATION = "A station number within the path's plant's own station count."
FILE = "The name and digest of the caller's own file."
CAPABILITY = "The token is a capability for its bearer: tests/test_invitation_{}.py."
INCIDENT_VALUES = ("/title", "/notes", "/starts_at", "/ends_at", "/stations_out/*")
PLANT_VALUES = (
    "/name",
    "/mount_other",
    "/seller_other",
    "/production_start",
    "/eic",
    "/array_overrides/*/position",
    "/array_overrides/*/dc_share",
)
REMINDER_INPUTS = {
    "/recipients/*": ADDRESS,
    "/times/*": TIME,
    "/expected_revision": VERSION,
    "/expected_member_set": VERSION,
    "/address_roles/*/address": ADDRESS,
    "/member_roles/*/address": ADDRESS,
    "/disclosure": VERSION,
}


def _plant_value(pointer: str) -> str:
    return {
        "/name": TEXT,
        "/mount_other": TEXT,
        "/seller_other": TEXT,
        "/eic": MARKET_CODE,
        "/array_overrides/*/position": AMOUNT,
        "/array_overrides/*/dc_share": AMOUNT,
    }.get(pointer, TIME)


def _incident_value(pointer: str) -> str:
    return {"/title": TEXT, "/notes": TEXT, "/stations_out/*": STATION}.get(pointer, TIME)


def _noted(route: str, method: str, inputs: Mapping[str, str]) -> dict[tuple[str, str, str], str]:
    return {(route, method, pointer): reason for pointer, reason in inputs.items()}


def _body(inputs: Mapping[str, str]) -> dict[str, str]:
    return {f"body:{pointer}": reason for pointer, reason in inputs.items()}


def _query(inputs: Mapping[str, str]) -> dict[str, str]:
    return {f"query:{name}": reason for name, reason in inputs.items()}


PAGED = (
    "api/tenants/",
    CHANGE_REQUESTS,
    TENANT + "sites/",
    TENANT + "trash/regions/",
    REGION + "location-change-requests/",
    REGION + "plants/",
    PLANT + "outage-candidates/",
    PLANT + "outages/",
)
REPORTS = (PLANT + "performance/", PLANT + "performance/export/")
INCIDENT_FORM = _body({pointer: _incident_value(pointer) for pointer in INCIDENT_VALUES})

# Inputs that name no record of any workspace, each with the reason it cannot reach another one.
NOT_REFERENCES: Mapping[tuple[str, str, str], str] = {
    **{(route, "GET", "query:page"): PAGE for route in PAGED},
    ("api/invitations/accept/", "POST", "body:/token"): CAPABILITY.format("acceptance"),
    ("api/invitations/preview/", "POST", "body:/token"): CAPABILITY.format("preview"),
    (CHANGE_REQUESTS + "<int:request_id>/approve/", "POST", "body:/review_fingerprint"): VERSION,
    (CHANGE_REQUESTS + "<int:request_id>/reject/", "POST", "body:/reason"): TEXT,
    (INVITATIONS, "POST", "body:/email"): INVITEE,
    **_noted(TENANT + "sites/", "POST", _body({p: _plant_value(p) for p in PLANT_VALUES})),
    **_noted(TENANT + "sites/preview/", "POST", _body({p: _plant_value(p) for p in PLANT_VALUES})),
    **_noted(REGION + "plants/", "POST", _body({p: _plant_value(p) for p in PLANT_VALUES})),
    **_noted(
        REGION + "location-change-requests/",
        "POST",
        _body({"/expected_revision": VERSION, "/reason": TEXT}),
    ),
    **_noted(REGION + "reminders/", "PUT", _body(REMINDER_INPUTS)),
    **_noted(REGION + "reminders/preview/", "POST", _body(REMINDER_INPUTS)),
    (REGION + "resubmit/", "POST", "body:/expected_revision"): VERSION,
    **_noted(
        PLANT,
        "PUT",
        _body({"/name": TEXT, "/production_start": TIME} | {"/expected_revision": VERSION}),
    ),
    **_noted(
        PLANT + "code/",
        "POST",
        _body({"/code": MARKET_CODE, "/expected_version": VERSION}),
    ),
    **_noted(
        PLANT + "capacity/",
        "POST",
        _body({"/first_day": TIME, "/inverter_station_count": AMOUNT}),
    ),
    **_noted(
        PLANT + "change-requests/incidents/",
        "POST",
        _body(
            {"/idempotency_key": KEY, "/reason": TEXT, "/expected_revision": VERSION}
            | {"/ends_at": TIME}
            | {f"/values{pointer}": _incident_value(pointer) for pointer in INCIDENT_VALUES}
        ),
    ),
    **_noted(
        PLANT + "change-requests/production/",
        "POST",
        _body(
            {
                "/changes/*/starts_at": TIME,
                "/changes/*/ends_at": TIME,
                "/changes/*/expected_revert_token": VERSION,
            }
            | {"/changes/*/source": TEXT, "/idempotency_key": KEY, "/reason": TEXT}
        ),
    ),
    **_noted(PLANT + "forecast/", "GET", _query({"date": TIME, "resolution_minutes": TIME})),
    **_noted(
        CANDIDATE + "confirm/", "POST", INCIDENT_FORM | _body({"/expected_revision": VERSION})
    ),
    (CANDIDATE + "link/", "POST", "body:/expected_revision"): VERSION,
    **_noted(
        CANDIDATE + "reject/", "POST", _body({"/expected_revision": VERSION, "/reason": TEXT})
    ),
    **_noted(PLANT + "outages/", "POST", INCIDENT_FORM | _body({"/idempotency_key": KEY})),
    **_noted(OUTAGE, "PUT", INCIDENT_FORM | _body({"/expected_revision": VERSION})),
    (OUTAGE + "cancel/", "POST", "body:/expected_revision"): VERSION,
    **_noted(OUTAGE + "resolve/", "POST", _body({"/expected_revision": VERSION, "/ends_at": TIME})),
    **{
        (route, "GET", pointer): TIME
        for route in REPORTS
        for pointer in ("query:start_date", "query:end_date", "query:forecast_time")
    },
    **_noted(
        PLANT + "production-plan/",
        "POST",
        _body(
            {
                "/plans/*/target_date": TIME,
                "/plans/*/decision_at": TIME,
                "/plans/*/source_version": TEXT,
                "/plans/*/hours/*/starts_at": TIME,
                "/plans/*/hours/*/energy_mwh": AMOUNT,
                "/plans/*/hours/*/shortfall_cost_per_mwh": AMOUNT,
                "/plans/*/hours/*/surplus_cost_per_mwh": AMOUNT,
                "/plans/*/hours/*/currency": AMOUNT,
            }
        ),
    ),
    **_noted(
        PLANT + "production/",
        "GET",
        _query({"start_date": TIME, "end_date": TIME, "resolution_minutes": TIME}),
    ),
    **_noted(
        PLANT + "production/changes/",
        "POST",
        _body(
            {
                "/changes/*/starts_at": TIME,
                "/changes/*/ends_at": TIME,
                "/changes/*/expected_revert_token": VERSION,
            }
            | {
                "/changes/*/source": TEXT,
            }
        ),
    ),
    **_noted(
        TENANT + "market-participant/",
        "PUT",
        _body({"/expected_revision": VERSION, "/organization_id": MARKET_CODE, "/name": TEXT}),
    ),
    **_noted(
        TENANT + "market-participant/balance-groups/",
        "POST",
        _body(
            {
                "/expected_revision": VERSION,
                "/starts_on": TIME,
                "/ends_before": TIME,
                "/group_name": TEXT,
                "/group_code": MARKET_CODE,
                "/damping_pct": AMOUNT,
            }
        ),
    ),
    **_noted(
        PLANT + "regime/",
        "POST",
        _body(
            {
                "/first_day": TIME,
                "/aggregator_name": TEXT,
                "/aggregator_code": MARKET_CODE,
                "/seller_other": TEXT,
                "/imbalance_cost_share_pct": AMOUNT,
                "/seller_fee_per_mwh": AMOUNT,
                "/seller_fee_currency": AMOUNT,
                "/scheme_other": TEXT,
                "/scheme_version": TEXT,
                "/scheme_addition": TEXT,
                "/scheme_ends_on": TIME,
                "/call_letter_reference": TEXT,
                "/call_letter_date": TIME,
                "/connection_agreement_date": TIME,
                "/acceptance_date": TIME,
                "/purchase_start": TIME,
                "/consumption_sites/*/name": TEXT,
                "/consumption_sites/*/subscriber_group_other": TEXT,
                "/consumption_sites/*/meter_code": MARKET_CODE,
            }
        ),
    ),
    **_noted(
        PLANT + "production/changes/preview/",
        "POST",
        _body(
            {"/changes/*/starts_at": TIME, "/changes/*/ends_at": TIME} | {"/changes/*/source": TEXT}
        ),
    ),
    **_noted(PLANT + "production/imports/", "POST", _body({"/file": FILE})),
    **_noted(
        PLANT + "production/imports/<int:job_id>/answers/",
        "POST",
        _body({"/column": TEXT, "/review_version": VERSION}),
    ),
    **_noted(
        PLANT + "production/imports/<int:job_id>/confirm/",
        "POST",
        _body({"/review_version": VERSION}),
    ),
}


MORNING = datetime(2026, 8, 19, 5, 40, tzinfo=UTC)
FIRST_DAY = MORNING.date() - timedelta(days=48)
CONNECTION_TIME = MORNING - timedelta(minutes=50)
RETRY_TIME = CONNECTION_TIME + timedelta(minutes=30)
DIRECTORY = {71: CODE, 82: OTHER_CODE}
POINT = (39, 35)


def _sun(at: datetime) -> float:
    hour = at.astimezone(TIMEZONE).hour + 0.5
    return round(
        max(0, math.sin(math.pi * (hour - 6) / 12)) * (0.75 + at.date().toordinal() % 7 / 25), 5
    )


def enroll_at_covered_point(operator: User, clock: Clock) -> tuple[Plant, User]:
    from pyracast.method_forecasts.capacity_save import save_capacity
    from pyracast.method_forecasts.operator import reconcile_method_facts, store_facts
    from pyracast.method_forecasts.retrospective import computable_period, start_retrospective
    from pyracast.plants.capacity import Correct
    from pyracast.plants.capacity import Values as CapacityValues
    from pyracast.plants.operations import create_plant
    from pyracast.plants.parameters import PlantParameters
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.domain import make_system
    from tests.support.method_issues import capacity_of
    from tests.support.production_files import import_file

    system = make_system(label="South")
    access = Member(system.member)
    region = submit_region(
        access, system.tenant.pk, name="South", latitude=POINT[0], longitude=POINT[1]
    )
    first = MORNING.date() - timedelta(days=67)
    plant = create_plant(
        access,
        system.tenant.pk,
        region.pk,
        PlantParameters(production_start=first - timedelta(days=5), name="South"),
        CapacityValues(30, 40, first - timedelta(days=5), mounting_type="tracking"),
    )
    approve_region(operator, region.pk, None, clock.now, verified_market_code=False)
    plant.refresh_from_db()
    boundary = datetime.combine(first, datetime.min.time(), TIMEZONE).astimezone(UTC)
    hour = timedelta(hours=1)
    import_file(
        system,
        plant,
        [
            ObservationInput(at, at + hour, round(20 * _sun(at), 3))
            for at in (boundary + i * hour for i in range(-24, 68 * 24))
        ],
    )
    assert ProductionObservation.objects.filter(plant=plant, starts_at__lt=boundary).count() == 24
    plant = save_capacity(
        access, system.tenant.pk, region.pk, plant.pk, 1, Correct(Row(1, first, 30, 40))
    )
    (automatic,) = reconcile_method_facts(clock.now)
    assert (automatic.plant_id, automatic.history_from, automatic.altitude_m) == (
        plant.pk,
        first,
        1000,
    )
    facts = store_facts(
        operator,
        plant,
        1150,
        first,
        "Survey",
        expected_revision=1,
        region_revision=plant.region.revision,
    )
    period = computable_period(plant, clock.now)
    assert period is not None
    assert period.first == first + timedelta(days=60)
    start_retrospective(
        operator,
        region.pk,
        period.first,
        period.first,
        period.times,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=clock.now,
    )
    drain(clock)
    assert MethodIssue.objects.filter(plant=plant, origin="retrospective", status="issued").exists()
    assert decide_review(operator, region.pk, "suspend", reason="Check readings")
    approve_region(operator, region.pk, None, clock.now, verified_market_code=False)
    trash_region(access, system.tenant.pk, region.pk)
    restore_region(access, system.tenant.pk, region.pk)
    plant.refresh_from_db()
    return plant, system.member


LIVE_METER_DAYS = 4


def sample_cold_entry(patch: pytest.MonkeyPatch) -> None:
    from pyracast.hosted_weather.plan import DAY, HistoryItem
    from pyracast.metering import scheduler
    from pyracast.method_forecasts import weather_feed_planning
    from pyracast.openmeteo.series import Model

    entry = weather_feed_planning._entry

    @cache
    def sample(first: date, end: date, zone: ZoneInfo, opened: datetime) -> dict[HistoryItem, int]:
        # Each midnight pair supplies two training days. Only the older site sees day 82.
        midnights = {end - age * DAY for age in (*range(2, 51, 2), 82)}
        return {
            item: priority
            for item, priority in entry(first, end, zone, opened).items()
            if (run := item.run_time)
            and (
                (run.hour == 18 and run.date() == end - DAY)
                or (run.date() in midnights and item.model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL))
            )
        }

    patch.setattr(weather_feed_planning, "_entry", sample)
    patch.setattr(scheduler, "HORIZON_DAYS", LIVE_METER_DAYS)


def start_weather(patch: pytest.MonkeyPatch | None = None) -> None:
    from pyracast.hosted_weather.capacity import lock_service
    from pyracast.hosted_weather.models import WeatherHistorySettings
    from pyracast.method_forecasts import background_admission, background_candidates
    from pyracast.openmeteo.access import configured_access

    WeatherHistorySettings.objects.get_or_create(pk=1)
    platform_observations(Point(40, 36))
    # The seeded account deadline predates both workspace histories.
    weather_history_reconcile.reconcile_weather_feeds(timezone.now())
    assert WeatherService.objects.get(mode="paid").rate_limited_until is None
    with transaction.atomic():
        lock_service("paid", configured_access())
    if patch is not None:
        hold_until = CONNECTION_TIME + timedelta(minutes=9)
        real_ready = background_admission.ready_weather

        def gated(now: datetime) -> models.QuerySet[WeatherFeed]:
            return WeatherFeed.objects.none() if now < hold_until else real_ready(now)

        patch.setattr(background_admission, "ready_weather", gated)
        patch.setattr(background_candidates, "ready_weather", gated)
    assert not HostedRun.objects.filter(latitude=POINT[0], longitude=POINT[1]).exists()


def held_weather(first: date = FIRST_DAY, final: date | None = None) -> None:
    from pyracast.hosted_weather.models import WeatherHistorySettings

    WeatherHistorySettings.objects.get_or_create(pk=1)
    first = min(first, CONNECTION_TIME.date() - timedelta(days=367))
    rows = []
    for key in sorted(
        complete_horizon(first, final or MORNING.date() + timedelta(days=2)),
        key=lambda k: (k.first_hour, k.model.value),
    ):
        named = key.kind == "single_run"
        count = 72 if named else 24
        samples = [_sun(key.first_hour + timedelta(hours=i)) for i in range(count)]
        rows.append(
            HostedRun(
                model=key.model,
                kind=key.kind,
                run_time=key.first_hour if named else None,
                first_hour=key.first_hour,
                hour_count=count,
                latitude=POINT[0],
                longitude=POINT[1],
                mode="paid",
                cell_latitude=POINT[0],
                cell_longitude=POINT[1],
                elevation_m=1000,
                ghi=[v * 820 for v in samples],
                dni=[v * 650 for v in samples],
                dhi=[v * 170 for v in samples],
                temperature_2m=[14 + 10 * v for v in samples],
                wind_speed_10m=[3.0] * count,
                request={},
                fetched_at=CONNECTION_TIME - timedelta(hours=1),
                sha256=hashlib.sha256(
                    json.dumps([key.model, key.first_hour.isoformat(), samples]).encode()
                ).hexdigest(),
            )
        )
    seed_hosted_runs(rows)
    platform_observations(Point(*POINT))
    # The seeded account deadline predates both workspace histories.
    weather_history_reconcile.reconcile_weather_feeds(timezone.now())
    assert WeatherService.objects.get(mode="paid").rate_limited_until is None
    sample = rows[0]
    HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256(sample.mode, sample.model, sample.kind),
        latitude=sample.latitude,
        longitude=sample.longitude,
        model=sample.model,
        mode=sample.mode,
        kind=sample.kind,
        first_hour=sample.first_hour,
        recorded_at=sample.fetched_at,
    )


def check_settled_view() -> None:
    from pyracast.method_forecasts.morning_opportunities import ensure_sealed_opportunity
    from pyracast.method_forecasts.morning_schedule import opportunity
    from pyracast.openmeteo.access import configured_access

    # A short-history neighbor may already have requested the final window view.
    access = configured_access()
    check = MORNING + timedelta(minutes=15)
    key = opportunity(Point(*POINT), access.mode, TIMEZONE.key, MORNING, check)
    repaired = MorningOpportunity.objects.get(check_at=MORNING + timedelta(minutes=10))
    assert repaired.all_gates_settled
    before = WeatherPurchaseAttempt.objects.count()
    view = ensure_sealed_opportunity(key, access, lambda: 0.0)
    assert isinstance(view, MorningOpportunity)
    assert (view.status, view.attempts, view.paid_budget_spent) == ("sealed", 0, False)
    assert view.weather_ids == repaired.weather_ids
    assert view.runs
    assert all(not run["requested"] for run in view.runs)
    assert WeatherPurchaseAttempt.objects.count() == before


def point_evidence() -> dict[str, list[tuple[Any, ...]]]:
    at = {"latitude": POINT[0], "longitude": POINT[1]}
    return {
        "weather": list(
            HostedRun.objects.filter(**at)
            .order_by("pk")
            .values_list(
                "model",
                "kind",
                "first_hour",
                "version",
                "sha256",
                "fetched_at",
                "availability__available_at",
            )
        ),
        "settlements": list(
            WeatherPurchaseAttempt.objects.filter(item__latitude=POINT[0], item__longitude=POINT[1])
            .order_by("pk")
            .values_list(
                "generation",
                "target_version",
                "purpose",
                "opportunity_at",
                "status",
                "armed_at",
                "received_at",
                "settled_at",
                "outcome",
                "charge_refunded_at",
            )
        ),
        "opportunities": list(
            MorningOpportunity.objects.filter(**at)
            .order_by("pk")
            .values_list(
                "reference_at",
                "check_at",
                "status",
                "paid_budget_spent",
                "attempts",
                "blocked_until",
                "key_refused",
                "started_at",
                "snapshot_at",
                "weather_ids",
                "runs",
                "outcomes",
                "all_gates_settled",
            )
        ),
        "spending": list(WeatherPointSpend.objects.filter(**at).values_list("entry_calls")),
    }


def weather_attempts(patch: pytest.MonkeyPatch, clock: Clock) -> list[tuple[object, ...]]:
    from pyracast.openmeteo import fetch
    from pyracast.openmeteo.client import HOSTS, open_client

    calls: list[tuple[object, ...]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        mode = next(mode for (mode, _), host in HOSTS.items() if request.url.host == host)
        params = request.url.params
        point = (params["latitude"], params["longitude"])
        attempt = WeatherPurchaseAttempt.objects.select_related("item").get(
            status="armed",
            item__latitude=point[0],
            item__longitude=point[1],
            item__mode=mode,
            item__model=key.model,
            item__kind=key.kind,
            item__first_hour=key.first_hour,
        )
        assert attempt.item.contract_sha256 == contract_sha256(mode, key.model, key.kind)
        assert attempt.armed_at == clock.now
        calls.append(
            (
                point,
                mode,
                contract_sha256(mode, key.model, key.kind),
                key.model,
                key.first_hour,
                attempt.buyer,
                attempt.purpose,
                attempt.opportunity_at,
                clock.now,
            )
        )
        data = weather_answer(request).json()
        hourly = data["hourly"]
        for index, stamp in enumerate(hourly["time"]):
            light = _sun(datetime.fromisoformat(stamp).replace(tzinfo=UTC) - timedelta(hours=1))
            hourly["shortwave_radiation"][index] = light * 820
            hourly["direct_normal_irradiance"][index] = light * 650
            hourly["diffuse_radiation"][index] = light * 170
            hourly["temperature_2m"][index] = 14 + 10 * light
            hourly["wind_speed_10m"][index] = 3.0
        if (
            attempt.buyer == "morning"
            and attempt.opportunity_at == MORNING
            and key.model == "icon_global"
        ):
            hourly["direct_normal_irradiance"][57] = None
        return httpx.Response(200, json=data)

    patch.setattr(
        fetch,
        "open_client",
        lambda transport, **hooks: open_client(
            transport if transport is not None else httpx.MockTransport(answer), **hooks
        ),
    )
    return calls


WEATHER_ROTATIONS = ("_rollovers", "_admissions", "_progress_checks")


def control_run(patch: pytest.MonkeyPatch, clock: Clock) -> None:
    class RunTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(clock.now.timestamp(), tz)

    def now() -> datetime:
        return clock.now

    # Model defaults retain the original callable even after the module's clock changes.
    for model in apps.get_models():
        for column in model._meta.concrete_fields:
            if column.default is timezone.now:
                patch.setitem(column.__dict__, "_get_default", now)
                patch.setattr(column, "default", now)
    patch.setattr(timezone, "now", now)
    session_clock = SimpleNamespace(time=lambda: clock.now.timestamp())
    patch.setattr("pyracast.accounts.sessions.time", session_clock)
    patch.setattr("pyracast.accounts.middleware.time", session_clock)
    patch.setattr("django.core.mail.message.datetime", RunTime)
    for module in (
        "epias",
        "metering.runtime",
        "notifications.runtime",
        "plants.runtime",
        "forecasts.runtime",
        "provider_retry",
    ):
        patch.setattr(f"pyracast.{module}.datetime", RunTime)
    for module in ("background.clock", "epias", "outbound"):
        patch.setattr(f"pyracast.{module}.time", SimpleNamespace(monotonic=clock.monotonic))
    for module in ("notifications.transmitting", "metering.official_schedules", "openmeteo.client"):
        patch.setattr(f"pyracast.{module}.monotonic", clock.monotonic)
    patch.setattr("secrets.randbelow", lambda n: 0)
    patch.setattr("django.middleware.csrf._get_new_csrf_string", lambda: "a" * 32)
    for name in WEATHER_ROTATIONS:
        patch.setattr(weather_history_reconcile, name, weather_history_reconcile._Rotation())
    ids = count(1)

    def identifier() -> UUID:
        return UUID(int=next(ids), version=4)

    patch.setattr("uuid.uuid4", identifier)
    for module in (
        "metering.lookup",
        "metering.market_admission",
        "metering.settlement_directory",
        "hosted_weather.coordination",
        "method_forecasts.outage_runtime",
        "accounts.authorization",
    ):
        patch.setattr(f"pyracast.{module}.uuid4", identifier)
    for model, name in (
        (NotificationDelivery, "message_token"),
        (RequestAttempt, "correlation_id"),
    ):
        token = model._meta.get_field(name)
        patch.setitem(token.__dict__, "_get_default", identifier)
        patch.setattr(token, "default", identifier)


@dataclass(frozen=True)
class Attempt:
    endpoint: str
    identity: int | None
    period: tuple[str, str] | None
    retry: bool
    at: datetime
    status: int


@dataclass
class Market:
    clock: Clock
    calls: list[tuple[int, Attempt]] = field(default_factory=list)
    sign_ins: list[datetime] = field(default_factory=list)

    def respond(self, request: httpx.Request) -> httpx.Response:
        now = self.clock.now
        if str(request.url) == AUTH_URL:
            self.sign_ins.append(now)
            return httpx.Response(201, text=TICKET)
        endpoint = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content) if request.content else {}
        identity = body.get("powerPlantId")
        period = (body["startDate"], body["endDate"]) if identity is not None else None
        answer = _market_answer(endpoint, identity, body, now)
        account = MarketAccount.objects.get(pk=1)
        assert account.work_id is not None
        assert account.lease_token is not None
        retry = False
        if account.kind == "look_up_eic":
            proposal = PlantCodeProposal.objects.get(pk=account.work_id)
            plant_id = proposal.plant_id
            retry = proposal.attempts > 1
        elif account.kind == "discover_first_kgup":
            discovery = ScheduleDiscoveryJob.objects.select_related(
                "connection_revision__connection"
            ).get(pk=account.work_id)
            plant_id = discovery.connection_revision.connection.plant_id
            retry = discovery.attempts > 1
        else:
            assert account.kind == "collect_epias"
            job = EpiasCollectionJob.objects.get(pk=account.work_id)
            plant_id = job.plant_id
            retry = job.attempts > 1
        self.calls.append(
            (plant_id, Attempt(endpoint, identity, period, retry, now, answer.status_code))
        )
        return answer


def _market_answer(
    endpoint: str, identity: int | None, body: dict[str, Any], now: datetime
) -> httpx.Response:
    if endpoint == "powerplant-list":
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": i, "eic": code, "name": f"Solar {i}", "shortName": str(i)}
                    for i, code in DIRECTORY.items()
                ]
            },
        )
    if endpoint in ("injection-quantity-powerplant-list", "power-plant-list-by-organization-id"):
        return httpx.Response(200, json={"items": []})
    assert endpoint == "realtime-generation"
    assert identity in DIRECTORY
    first = datetime.fromisoformat(body["startDate"])
    assert datetime.fromisoformat(body["endDate"]) == first + timedelta(hours=23)
    if (
        identity == 71
        and first.date() == MORNING.date() - timedelta(days=1)
        and now == CONNECTION_TIME
    ):
        return httpx.Response(503)
    items = []
    for hour in range(24):
        at = first + timedelta(hours=hour)
        if identity == 82 and hour == 11:
            continue
        value = round(_sun(at) * (60 if identity == 71 else 20), 3)
        items.append(
            {
                "date": at.isoformat(),
                "hour": at.strftime("%H:%M"),
                "powerPlantId": identity,
                "total": value,
                "sun": value,
            }
        )
    return httpx.Response(200, json={"items": items, "page": {**body["page"], "total": len(items)}})


@contextmanager
def copied_history(market: Market) -> Iterator[None]:
    # Both mornings need real commits and fresh worker connections. A savepoint cannot
    # isolate them. PostgreSQL requires an idle source database while copying it.
    source = connection.settings_dict["NAME"]
    assert source.startswith("test_")
    name = f"{source.removeprefix('test_')[:24]}_history_{uuid4().hex[:16]}"
    target = sql.Identifier(name)
    connections.close_all()
    with connection._nodb_cursor() as cursor:
        cursor.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(target, sql.Identifier(source))
        )
        try:
            with pytest.MonkeyPatch.context() as patch:
                for database in connections.all():
                    if database.settings_dict["NAME"] == source:
                        patch.setitem(database.settings_dict, "NAME", name)
                patch.setattr(market.clock, "now", market.clock.now)
                patch.setattr(market.clock, "seconds", market.clock.seconds)
                patch.setattr(market, "calls", market.calls.copy())
                patch.setattr(market, "sign_ins", market.sign_ins.copy())
                patch.setattr(mail, "outbox", mail.outbox.copy())
                for rotation in WEATHER_ROTATIONS:
                    patch.setattr(
                        weather_history_reconcile,
                        rotation,
                        deepcopy(getattr(weather_history_reconcile, rotation)),
                    )
                patch.setattr(
                    weather_extension_discovery,
                    "_failures",
                    deepcopy(weather_extension_discovery._failures),
                )
                patch.setattr(
                    retrospective_reconcile,
                    "_planner",
                    deepcopy(retrospective_reconcile._planner),
                )
                yield
        finally:
            connections.close_all()
            cursor.execute(sql.SQL("DROP DATABASE {}").format(target))


def _run_queued(
    broker: StubBroker, actors: Mapping[str, QueueActor[[int], None]], clock: Clock
) -> list[str]:
    work: list[str] = []
    for queue in broker.queues.values():
        while not queue.empty():
            message = Message.decode(queue.get_nowait())
            if message.actor_name == METHOD_ISSUE.actor:
                deliver_method_issue(message.args[0], monotonic=clock.monotonic)
            elif message.actor_name == "collect_morning_weather":
                deliver_morning_opportunity(
                    message.args[0], monotonic=clock.monotonic, wait=clock.sleep
                )
            elif message.actor_name == "deliver_weather_feed":
                deliver_weather_feed(message.args[0], monotonic=clock.monotonic, sleep=clock.sleep)
            else:
                actors[message.actor_name](*message.args)
            queue.task_done()
            work.append(message.actor_name)
    return work


def drain(clock: Clock) -> None:
    broker = StubBroker()
    actors = register_actors(broker)
    background = dict(phases(actors, clock.now))["background"]
    work: list[str] = []
    for _ in range(150):
        # Backfill admits one day at a time. Always check a full cycle before declaring idle.
        outcome = background() if work == [METERING.actor] else None
        if outcome is not None:
            assert not outcome.error
            if outcome.published:
                work = _run_queued(broker, actors, clock)
                continue
        assert not dispatch_cycle(actors, clock.now)
        work = _run_queued(broker, actors, clock)
        if not work:
            assert reserve(clock.now) is None
            account = MarketAccount.objects.get(pk=1)
            assert account.reserved_until is None
            assert account.lease_token is None
            assert account.provider_pause_until is None
            return
    pytest.fail(f"Work did not drain at {clock.now}")


@dataclass
class Applicant:
    member: User
    tenant: Tenant
    client: Client
    plant: Plant
    responses: list[tuple[int, dict[str, Any]]] = field(default_factory=list)

    @property
    def url(self) -> str:
        return (
            f"/api/tenants/{self.tenant.pk}/regions/{self.plant.region_id}/plants/{self.plant.pk}/"
        )

    @property
    def recipient(self) -> str:
        return f"forecast-{self.member.email}"

    def code(self, status: int = 200, **data: object) -> dict[str, Any]:
        url = self.url + "code/"
        response = (
            self.client.post(url, data, content_type="application/json")
            if data
            else self.client.get(url)
        )
        assert response.status_code == status, response.content
        answer: dict[str, Any] = response.json()
        self.responses.append((status, answer))
        return answer

    def confirm(self) -> None:
        state = self.code()
        assert state["proposal"]["state"] == "found"
        proposal = state["proposal"]["id"]
        self.code(
            409,
            operation="connect",
            proposal_id=proposal,
            expected_version=self.responses[0][1]["version"],
        )
        result = self.code(
            operation="connect", proposal_id=proposal, expected_version=state["version"]
        )
        assert result["proposal"]["state"] == "accepted"

    def approve(self, operator: User) -> None:
        self.plant.refresh_from_db()
        approve_region(
            operator,
            self.plant.region_id,
            None,
            timezone.now(),
            verified_market_code=_has_verified_market_code(self.plant),
        )
        self.plant.refresh_from_db()

    def schedule(self) -> None:
        confirmed_save(
            self.member,
            self.tenant.pk,
            self.plant.region_id,
            enabled=True,
            recipients=[self.recipient],
            include_workspace_members=False,
            hide_recipients=True,
            times=["09:00"],
            language="en",
            now=timezone.now(),
        )

    def report_outage(self) -> None:
        create_incident(
            Member(self.member),
            self.tenant.pk,
            self.plant.region_id,
            self.plant.pk,
            idempotency_key=uuid4(),
            kind="inverter",
            title="South inverter stopped",
            notes="Check cable",
            starts_at=timezone.now() - timedelta(hours=1),
            ends_at=None,
            effect="unknown",
            stations_out=[],
            available_dc_mw=None,
        )

    def responses_for_day(self, day: date) -> dict[str, bytes]:
        period = {"start_date": day.isoformat(), "end_date": day.isoformat()}
        routes: dict[str, dict[str, str | int]] = {
            "code/": {},
            "production/": dict(period),
            "performance/": dict(period),
            "forecast/": {"date": day.isoformat(), "resolution_minutes": 60},
        }
        serialized = {}
        for path, query_values in routes.items():
            response = self.client.get(self.url + path, query_values)
            assert response.status_code == 200, response.content
            serialized[path] = response.content
        return serialized

    def enter_older_days(self, first: date) -> None:
        # Keep the overlapping recent days, partial response and retry on the live meter path.
        start = datetime.combine(first, time.min, TIMEZONE)
        hours = ((MORNING.date() - first).days - LIVE_METER_DAYS) * 24
        configuration = self.plant.current_configuration_id
        assert configuration is not None
        starts = (start + timedelta(hours=i) for i in range(hours))
        for batch in batched(starts, 31 * 24, strict=False):
            result = change_production(
                Member(self.member),
                self.tenant.pk,
                self.plant.region_id,
                self.plant.pk,
                configuration_id=configuration,
                unit="MWh",
                changes=[edit(at, round(_sun(at) * 60, 3)) for at in batch],
            )
            assert result["created"] == len(batch)

    def correct(self) -> None:
        start = CONNECTION_TIME.replace(minute=0, hour=10) - timedelta(days=2)
        configuration = self.plant.current_configuration_id
        assert configuration is not None
        revision = None
        for value in (12, 14):
            change_production(
                Member(self.member),
                self.tenant.pk,
                self.plant.region_id,
                self.plant.pk,
                configuration_id=configuration,
                unit="MWh",
                changes=[edit(start, value, revision_id=revision)],
            )
            revision = ProductionObservation.objects.filter(plant=self.plant).latest("pk").pk
        assert ProductionObservation.objects.filter(plant=self.plant).count() == 2

    def bin(self) -> None:
        trash_region(Member(self.member), self.tenant.pk, self.plant.region_id)

    def restore(self) -> None:
        restore_region(Member(self.member), self.tenant.pk, self.plant.region_id)


def applicant(label: str, code: str, start: date) -> Applicant:
    user = User.objects.create(
        username=label, email=f"{label}@example.com", date_joined=timezone.now()
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    tenant = Tenant.objects.create(name=label)
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
    client = Client()
    sessions = count(1)
    with pytest.MonkeyPatch.context() as login:
        login.setattr(
            "django.contrib.sessions.backends.base.get_random_string",
            lambda *args, **kwargs: f"{user.pk:016}{next(sessions):016}",
        )
        client.force_login(user)
    response = client.post(
        f"/api/tenants/{tenant.pk}/sites/",
        {
            "name": label,
            "latitude": POINT[0],
            "longitude": POINT[1],
            "mount_card": "tracker",
            "dc_capacity_mw": 130 if label == "North" else 40,
            "permitted_power_mw": 100 if label == "North" else 30,
            "production_start": start,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    space = Applicant(user, tenant, client, Plant.objects.get(pk=response.json()["plant"]["id"]))
    version = space.code()["version"]
    space.code(400, operation="propose", expected_version=version, code="")
    space.code(operation="propose", expected_version=version, code=code)
    return space


type Record = dict[str, Any]
type Table = type[models.Model]
type Rows = dict[Table, list[Record]]


def observation_digests() -> dict[tuple[str, str], str]:
    shared = {
        model._meta.db_table
        for model in (
            HostedRun,
            HostedRunRecheck,
            MorningOpportunity,
            HostedRunEvidence,
            HostedRunAvailability,
            WeatherPurchaseAttempt,
            WeatherAcquisitionConflict,
            WeatherReceipt,
            WeatherUsage,
            WeatherService,
            WeatherTerms,
            WeatherIncident,
            WeatherPeriod,
            WeatherGridChange,
            WeatherGridDisposition,
            WeatherArchiveFloor,
            WeatherDiscoveryCursor,
            WeatherExtensionSpan,
            WeatherExtensionDay,
            WeatherFeed,
            WeatherPointSpend,
            WeatherPointRepairAllowance,
        )
    }
    return {key: digest for key, digest in database_fingerprint().items() if key[0] in shared}


def _primary_key(model: Table) -> str:
    column = model._meta.pk.column
    assert column is not None
    return column


def _references(model: Table) -> dict[str, Table]:
    return {
        f.column: f.related_model
        for f in model._meta.concrete_fields
        if isinstance(f, models.ForeignKey) and f.related_model is not None
    }


def _workspace_rows(a: Applicant) -> Rows:
    roots = (a.member, a.tenant, a.plant.region, a.plant)
    selected: dict[Table, set[int]] = {type(obj): {obj.pk} for obj in roots}
    rows: Rows = {}
    with connection.cursor() as cursor:
        for model in apps.get_models():
            if (
                not model._meta.managed
                or model._meta.proxy
                or (not _references(model) and model not in selected)
            ):
                continue
            cursor.execute(
                sql.SQL("SELECT row_to_json(t) FROM {} t ORDER BY {}").format(
                    sql.Identifier(model._meta.db_table), sql.Identifier(_primary_key(model))
                )
            )
            if records := [row for (row,) in cursor.fetchall()]:
                rows[model] = records
    # Follow dependants only. Following parents would admit the operator and then other tenants.
    pending = True
    while pending:
        pending = False
        for model, records in rows.items():
            if model in (User, Tenant):
                continue
            references = _references(model)
            for record in records:
                key = record[_primary_key(model)]
                if key in selected.get(model, ()):
                    continue
                if (model is OutboundMail and record["recipient"] == a.member.email) or any(
                    record[column] in selected.get(target, ())
                    for column, target in references.items()
                ):
                    selected.setdefault(model, set()).add(key)
                    pending = True
    return {
        model: [row for row in rows[model] if row[_primary_key(model)] in keys]
        for model, keys in selected.items()
    }


@dataclass
class Comparison:
    operator: User
    rows: Rows
    identifiers: dict[str, int] = field(default_factory=dict)
    ranks: dict[Table, dict[int, int]] = field(init=False)

    def __post_init__(self) -> None:
        self.ranks = {
            model: {row[_primary_key(model)]: index for index, row in enumerate(records, 1)}
            for model, records in self.rows.items()
        }

    def rank(self, model: Table, key: int) -> int:
        assert key in self.ranks.get(model, {}), (model, key)
        return self.ranks[model][key]

    def response(self, body: bytes) -> bytes:
        tables: dict[bytes, Table] = {
            b'"plant_id":': Plant,
            b'"configuration_id":': PlantConfiguration,
            b'"configuration":{"id":': PlantConfiguration,
            b'"forecast_id":': MethodIssue,
            b'"snapshot_id":': EpiasSnapshot,
        }

        def identifier(match: re.Match[bytes]) -> bytes:
            prefix = match[1]
            return prefix + str(self.rank(tables[prefix], int(match[2]))).encode()

        fields = b"|".join(map(re.escape, tables))
        return re.sub(rb"(" + fields + rb")(\d+)", identifier, body)

    def text(self, text: str) -> str:
        def identifier(match: re.Match[str]) -> str:
            key = str(UUID(match[0]))
            return f"uuid-{self.identifiers.setdefault(key, len(self.identifiers) + 1)}"

        paths = {"/app/w/": Tenant, "/plants/": Region, "/proposals/": PlantCodeProposal}

        def link(match: re.Match[str]) -> str:
            return match[1] + str(self.rank(paths[match[1]], int(match[2])))

        text = re.sub(r"(/app/w/|/plants/|/proposals/)(\d+)(?=/)", link, text)
        return re.sub(
            r"\b[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}\b", identifier, text
        )

    def _embedded(self, model: Table, row: Record) -> None:
        target: Table
        if model is MethodIssue:
            manifest = row["inputs"]
            for key, target in (
                ("meter_snapshot_ids", EpiasSnapshot),
                ("incident_revision_ids", IncidentRevision),
            ):
                if key in manifest:
                    manifest[key] = [self.rank(target, pk) for pk in manifest[key]]
            for payload in (row["payloads"] or {}).values():
                configuration = payload["configuration"]
                configuration["id"] = self.rank(PlantConfiguration, configuration["id"])
        if model is OutageDetectionScan:
            checkpoint = row["checkpoint"]
            if checkpoint.get("meter_identity") is not None:
                checkpoint["meter_identity"] = self.rank(
                    EpiasConnectionRevision, checkpoint["meter_identity"]
                )
        if model is NotificationDelivery and row["prepared_message"]:
            context = row["prepared_message"]["report_context"]
            context["plant_id"] = self.rank(Plant, context["plant_id"])
            for day in context["days"]:
                if day["issue_id"] is not None:
                    day["issue_id"] = self.rank(MethodIssue, day["issue_id"])
                day["incident_revision_ids"] = [
                    self.rank(IncidentRevision, pk) for pk in day["incident_revision_ids"]
                ]
                for kind in ("normal", "outage"):
                    if day[kind]:
                        configuration = day[kind]["configuration"]
                        configuration["id"] = self.rank(PlantConfiguration, configuration["id"])
        if model is PlantEvent:
            details = row["details"]
            for key, target in (
                ("configuration_id", PlantConfiguration),
                ("proposal_id", PlantCodeProposal),
                ("accepted_by", User),
                ("restored_from", PlantCodeProposal),
            ):
                if details.get(key) is not None:
                    details[key] = self.rank(target, details[key])
        if model is OutboundMail and "subject_id" in row["context"]:
            row["context"]["subject_id"] = str(
                self.rank(AuditEvent, int(row["context"]["subject_id"]))
            )

    def snapshot(self) -> dict[str, list[Record]]:
        result = {}
        for model, records in sorted(self.rows.items(), key=lambda pair: pair[0]._meta.label):
            pk = _primary_key(model)
            for row in records:
                self._embedded(model, row)
                row[pk] = self.rank(model, row[pk])
                for column, target in _references(model).items():
                    value = row[column]
                    if value is None or target in (HostedRun, HostedRunRecheck):
                        continue
                    if target is User and value == self.operator.pk:
                        row[column] = "operator"
                    else:
                        row[column] = self.rank(target, value)
            result[model._meta.label] = json.loads(self.text(json.dumps(records, sort_keys=True)))
        return result


def comparison_for(a: Applicant, operator: User) -> Comparison:
    return Comparison(operator, _workspace_rows(a))


def _withdrawal_neighbour(patch: pytest.MonkeyPatch, run: HostedRun, now: datetime) -> Plant:
    from pyracast.accounts.authorization import Platform
    from pyracast.forecasts.models import CollectionJob
    from pyracast.method_forecasts.inputs import current_site_location_change_id
    from pyracast.method_forecasts.retrospective import latest_facts
    from pyracast.plants.approval import ReviewSnapshot, mark_location_error
    from pyracast.plants.models import PlantMethodFacts
    from pyracast.regions.operations import correct_location
    from tests.support.method_issues import HISTORY_FROM, neutral_plant
    from tests.support.retrospective import held_issue

    with patch.context() as neighbour:
        system, plant = neutral_plant(neighbour, label="Neighbour")
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    old = enroll(system, plant, patch, at=now - timedelta(days=2))
    access = Platform(system.admin)
    for coordinate in (39.004, 40, 39):
        region = plant.region
        if coordinate == 40:
            mark_location_error(
                system.admin,
                region.pk,
                reason="Wrong point",
                seen=ReviewSnapshot(region.status, region.revision),
            )
        correct_location(
            access, region.pk, expected_revision=region.revision, latitude=coordinate, longitude=35
        )
        approve_region(system.admin, region.pk, None, now, verified_market_code=False)
        plant.refresh_from_db()
        assert latest_facts(plant, now) is None
    trash_region(access, system.tenant.pk, plant.region_id)
    restore_region(access, system.tenant.pk, plant.region_id)
    plant.refresh_from_db()
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=old.revision + 1,
        source_run=run,
        altitude_m=run.elevation_m,
        history_from=HISTORY_FROM,
        origin="system",
        latitude=39,
        longitude=35,
        recorded_at=now,
        site_location_change_id=current_site_location_change_id(plant.region_id),
    )
    held_issue(facts, issued_at=now)
    return plant


def _replace_and_purge(plant: Plant, operator: User, run: HostedRun, now: datetime) -> None:
    from pyracast.method_forecasts.retrospective import latest_facts, start_withdrawal_replacement
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    facts = latest_facts(plant, now)
    assert facts
    assert plant.withdrawal_impacts.filter(withdrawal_id=run.pk).exists()
    request = start_withdrawal_replacement(
        operator,
        run.pk,
        plant.region_id,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=now,
    )
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "replaced", unit.reason
    _purge_withdrawal_site(plant, operator, now)


def _purge_withdrawal_site(plant: Plant, operator: User, now: datetime) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.plants.models import PlantFactsValidity, PlantMethodFacts, WithdrawalIssueImpact
    from pyracast.trash import RETENTION, purge_expired

    trash_region(Platform(operator), plant.region.tenant_id, plant.region_id)
    for _ in range(5):
        purge_expired(now + RETENTION + timedelta(seconds=1))
        if not Plant.objects.filter(pk=plant.pk).exists():
            break
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    assert not WithdrawalIssueImpact.objects.filter(plant=plant).exists()
    assert not PlantFactsValidity.objects.filter(plant=plant).exists()


def withdrawal_twin(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, *, peer: bool
) -> dict[str, object]:
    from django.core.management import call_command

    from pyracast.accounts.authorization import Platform
    from pyracast.forecast_method.contract import Member as WeatherMember
    from pyracast.forecasts.models import CollectionJob
    from pyracast.hosted_weather.models import HostedRunWithdrawal, WeatherPointSpend
    from pyracast.method_forecasts.status import export_inputs
    from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )
    from tests.support.method_email import prepared_message
    from tests.support.morning import MINUTE, REFERENCE, TOMORROW, build_morning, morning_version
    from tests.support.retrospective import SLOT, held_run
    from tests.support.weather_accounts import seed_services

    call_command("flush", verbosity=0, interactive=False)
    seed_services()
    with monkeypatch.context() as patch:
        scenario = build_morning(patch, settings)
        morning_version(scenario)
        scenario.cycle(REFERENCE)
        issue = scenario.rows().get(target_date=TOMORROW)
        run = HostedRun.objects.get(pk=next(iter(issue.inputs["target_runs"].values()))["id"])
        original = list(scenario.rows().values())
        at = REFERENCE + 20 * MINUTE
        scenario.cycle(at)
        delivery = NotificationDelivery.objects.get(scheduled_for=at)
        before = prepared_message(delivery.pk, at)
        CollectionJob.objects.filter(status="pending", binding=scenario.system.binding).update(
            status="succeeded"
        )
        scenario.now = now = REFERENCE + timedelta(hours=5)
        region = scenario.plant.region
        with transaction.atomic():
            ensure_weather_feed(region.latitude, region.longitude, region.timezone, now)
        for model in (WeatherMember.ICON_GLOBAL, WeatherMember.GFS):
            held_run(
                SLOT.replace(hour=0, minute=0),
                fetched_at=now,
                member=model,
                elevation_m=run.elevation_m,
            )
        neighbour = _withdrawal_neighbour(patch, run, now) if peer else None
        access = Platform(scenario.system.admin)
        preview = preview_run_withdrawal(access, run.pk, now=now)
        decision = withdraw_hosted_run(
            access, run.pk, reason="Fault", preview_token=preview.token, now=now
        )
        if neighbour:
            _replace_and_purge(neighbour, access.user, run, now)
        assert HostedRunWithdrawal.objects.get(pk=run.pk) == decision
        assert list(scenario.rows().values()) == original
        assert prepared_message(delivery.pk, at) == before
        replay = export_inputs(scenario.plant, REFERENCE)
        assert replay["digests_equal"]
        spending = list(WeatherPointSpend.objects.order_by("pk").values())
        assert spending
        _purge_withdrawal_site(scenario.plant, access.user, now)
        assert HostedRunWithdrawal.objects.get(pk=run.pk) == decision
        assert HostedRun.objects.get(pk=run.pk).sha256 == run.sha256
        assert list(WeatherPointSpend.objects.order_by("pk").values()) == spending
        return {
            "inputs": issue.inputs,
            "replay": replay,
            "mail_and_workbook": before,
            "repair": decision.replacement_state,
            "purchases": len(scenario.received),
        }
