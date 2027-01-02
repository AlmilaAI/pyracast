import fcntl
import gzip
import hashlib
import json
import math
import os
import re
import uuid
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from functools import cache
from io import BytesIO
from itertools import batched, count
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Self
from uuid import UUID, uuid4
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, models, transaction
from django.test import Client
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import reverse
from django.utils import timezone
from dramatiq import Actor as QueueActor
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker
from psycopg import sql

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import Member
from pyracast.accounts.feed_tokens import mint_feed_token
from pyracast.accounts.invitations import RESEND
from pyracast.accounts.models import (
    PLANT_NOTICE_MAIL,
    Membership,
    OutboundMail,
    OutboundMailKind,
    PortfolioFeedToken,
    SupportChange,
    SupportRead,
    SupportVisit,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.api.permissions import PLANT, REGION, TENANT
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.queries import request_detail
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient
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
from pyracast.incidents.models import (
    IncidentRevision,
    OpenLossAnswer,
    OutageCandidate,
    OutageCandidateEvidence,
    OutageReviewStatus,
    PlantIncident,
)
from pyracast.incidents.operations import create_incident
from pyracast.links.connections import change as change_link
from pyracast.metering.code_state import reviewed_market_code, workspace_code_state
from pyracast.metering.directory_models import (
    DirectoryContent,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryNameNotice,
    DirectoryRefresh,
    DirectoryScope,
)
from pyracast.metering.jobs import pending_epias_ids
from pyracast.metering.market_admission import OUTAGE_PAUSE, reserve
from pyracast.metering.market_priority import METER, leading_unpaused
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasMeterEvidence,
    EpiasSnapshot,
    MarketAccount,
    MeterCollection,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterRequirement,
    MeterSend,
    MeterWithdrawal,
    OfficialEdition,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge, record_mapping_state
from pyracast.method_forecasts import (
    issue,
    retrospective_reconcile,
    weather_extension_discovery,
    weather_history_reconcile,
)
from pyracast.method_forecasts.background_admission import (
    background_projections_allowed,
)
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open
from pyracast.method_forecasts.projection_priority import projection_priorities
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_history_delivery import deliver_weather_feed
from pyracast.notifications.models import (
    NotificationDelivery,
    ReminderMemberRole,
    ReminderRecipient,
    UnreachableAddress,
    UnreachableState,
)
from pyracast.notifications.recipients import recipient_key
from pyracast.openmeteo.series import Point
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import METER_ACQUISITION, METERING, METHOD_ISSUE, register_actors
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Row, capacity_rows, current_capacity
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantMethodFacts,
    PlantRegime,
    PlantRegimeRow,
    ProductionImport,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_changes import change_production
from pyracast.plants.regime import latest_regime, regime_rows
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from pyracast.trash import restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, address, labelled, make_system
from tests.support.epias import TICKET
from tests.support.filed_plans import declaration, record_for
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.immutable_rows import replace_rows
from tests.support.market_prices import direction_rows, marginal_price_rows, price_rows
from tests.support.meter_periods import CODE, OTHER_CODE, job_for
from tests.support.metering import shorten_meter_history
from tests.support.method_issues import capacity_of, enrol_capacity, enroll
from tests.support.notifications import confirmed_save
from tests.support.plan_link import MarketServer
from tests.support.plant_operations import record_answered_partial_loss
from tests.support.production_changes import edit, revert_token
from tests.support.series_reads import ROWS, SeriesReads, local_day
from tests.support.stop_questions import asked_stop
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
    partial_incident: PlantIncident
    open_loss_answer: OpenLossAnswer
    refused_stop: OutageCandidate
    location_change: RegionLocationChangeRequest
    issue: MethodIssue
    observation: ProductionObservation
    production_import: ProductionImport
    import_job: ProductionImportJob
    hourly_meter_mwh: float
    code_proposal: PlantCodeProposal
    connection_id: int
    feed_token: PortfolioFeedToken
    unreachable: UnreachableAddress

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


def _refused_stop(screens: WorkspaceScreens) -> OutageCandidate:
    card = asked_stop(screens.plant, NOW - timedelta(hours=30), NOW - timedelta(hours=26))
    card.review_status = OutageReviewStatus.REJECTED
    card.reviewed_at, card.reviewed_by = NOW, screens.admin
    card.save(update_fields=("review_status", "reviewed_at", "reviewed_by"))
    return card


def _open_partial_loss(
    monkeypatch: pytest.MonkeyPatch, screens: WorkspaceScreens, canary: str
) -> tuple[PlantIncident, OpenLossAnswer]:
    return record_answered_partial_loss(
        monkeypatch,
        screens.admin,
        screens.tenant.pk,
        screens.plant.region_id,
        screens.plant,
        answered_at=NOW - timedelta(days=8),
        title=labelled("Reduced panel output", canary),
        notes=labelled("Waiting for module check", canary),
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
    record_for(plant, system.member, day=local_day(-1))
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
        field_sources={
            "licence_kind": "declared",
            "seller": "declared",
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
        for entry, day, seller, seller_other in (
            (1, date(2025, 1, 1), "self", None),
            (2, date(2026, 12, 1), "aggregator", None),
            (3, date(2026, 12, 31), "other", labelled("Sister company", canary)),
        ):
            PlantRegimeRow.objects.create(
                regime=extra_regime,
                plant=plant,
                entry=entry,
                first_day=day,
                licence_kind="licensed",
                seller=seller,
                seller_other=seller_other,
                field_sources={
                    "licence_kind": "declared",
                    "seller": "declared",
                    **({"seller_other": "declared"} if seller_other else {}),
                },
            )
    partial_incident, open_loss_answer = _open_partial_loss(monkeypatch, screens, canary)
    return WorkspaceObjects(
        screens,
        canary,
        _rejected_region(screens, canary),
        _active_incident(screens, canary),
        partial_incident,
        open_loss_answer,
        _refused_stop(screens),
        _pending_location_change(screens, canary),
        issue,
        observation,
        production_import,
        import_job,
        hourly_meter_mwh,
        code_proposal,
        change_link(Member(screens.admin), screens.tenant.pk, "start"),
        mint_feed_token(Member(screens.admin), screens.tenant.pk, label=f"Feed {canary}")[0],
        UnreachableAddress.objects.create(
            tenant=screens.tenant,
            membership=Membership.objects.get(tenant=screens.tenant, user=screens.viewer),
            address=screens.viewer.email,
            key=recipient_key(screens.viewer.email),
            state=UnreachableState.REFUSED,
            returned_on=NOW.date(),
            opened_at=NOW,
        ),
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
    admin_client = client_for(b.screens.admin)
    from pyracast.accounts.security import strongest_factor
    from tests.support.step_up import with_proof

    with_proof(
        admin_client,
        b.screens.admin,
        strongest_factor(b.screens.admin).value,
        age=5,
        reauthenticated=True,
    )
    clients: dict[Actor, Client] = {
        "administrator": admin_client,
        "viewer": client_for(b.screens.viewer),
        "visit": operator,
    }
    before = set(database_fingerprint())
    start = _next_id_above_every_sequence()
    a = workspace_objects(monkeypatch, canary=f"canary-a-{uuid4().hex}")
    for member in (a.screens.admin, a.screens.viewer):
        session = client_for(member).get("/api/session/")
        assert session.status_code == 200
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


type MeasuredDays = dict[str, set[object]]


def _by_day(dates: Iterable[str], hours: Iterable[tuple[str, object]]) -> MeasuredDays:
    days: MeasuredDays = {day: set() for day in dates}
    for day, measured in hours:
        if measured is not None:
            days.setdefault(day, set()).add(measured)
    return days


def _measured_in_report(body: Any) -> MeasuredDays:
    return _by_day(
        (day["date"] for day in body["days"]),
        ((day["date"], hour["actual_energy_mwh"]) for day in body["days"] for hour in day["hours"]),
    )


def _measured_in_workbook(workbook: Any) -> MeasuredDays:
    daily, hourly, about = workbook["sheets"]
    assert about[1][1]
    assert about[2][1]
    header_idx = next(idx for idx, row in enumerate(daily) if row and row[0] == "Date")
    day_dates = [
        row[0].date().isoformat() if isinstance(row[0], datetime) else row[0].isoformat()
        for row in daily[header_idx + 1 :]
        if row and row[0] is not None
    ]
    return _by_day(
        day_dates,
        ((row[0].date().isoformat(), row[3]) for row in hourly[1:]),
    )


def _measured_in_error_cost(body: Any) -> MeasuredDays:
    days = _measured_in_report(body)
    period = {local_day(METERED_DAY).isoformat(), local_day(METERED_DAY + 1).isoformat()}
    return {day: values for day, values in days.items() if values or day in period}


def _measured_in_error_cost_workbook(workbook: Any) -> MeasuredDays:
    daily, hourly, about = workbook["sheets"]
    assert about[1][1]
    assert about[2][1]
    header_idx = next(idx for idx, row in enumerate(daily) if row and row[0] == "Date")
    day_dates = [
        row[0].date().isoformat() if isinstance(row[0], datetime) else row[0].isoformat()
        for row in daily[header_idx + 1 :]
        if row and row[0] is not None
    ]
    days = _by_day(
        day_dates,
        (
            (row[0].date().isoformat(), row[6])
            for row in hourly[1:]
            if row and row[0] is not None and row[6] is not None
        ),
    )
    period = {local_day(METERED_DAY).isoformat(), local_day(METERED_DAY + 1).isoformat()}
    return {day: values for day, values in days.items() if values or day in period}


def _measured_in_plant_export(workbook: Any) -> MeasuredDays:
    hourly, daily, _outages, facts = workbook["sheets"]
    assert facts[1][1]
    header_idx = next(idx for idx, row in enumerate(hourly) if row and row[0] == "Date")
    day_dates = [
        row[0].date().isoformat() if isinstance(row[0], datetime) else row[0].isoformat()
        for row in daily[1:]
        if row and row[0] is not None
    ]
    return _by_day(
        day_dates,
        (
            (row[0].date().isoformat(), row[3])
            for row in hourly[header_idx + 1 :]
            if row and row[3] is not None
        ),
    )


def _metered_days(objects: WorkspaceObjects) -> MeasuredDays:
    hourly = objects.hourly_meter_mwh
    # The meter records every hour of the metered day and nothing on the next.
    return {
        local_day(METERED_DAY).isoformat(): {hourly},
        local_day(METERED_DAY + 1).isoformat(): set(),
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
REFUSED_STOP_SLOTS: Mapping[str, Source] = {
    **PLANT_SLOTS,
    "path:candidate_id": lambda objects: objects.refused_stop.pk,
}
INCIDENT_SLOTS: Mapping[str, Source] = {
    **PLANT_SLOTS,
    "path:incident_id": lambda objects: objects.incident.pk,
}
STILL_OPEN_SLOTS: Mapping[str, Source] = {
    **PLANT_SLOTS,
    "path:incident_id": lambda objects: objects.partial_incident.pk,
    "body:/previous_answer_id": lambda objects: objects.open_loss_answer.pk,
}
INVITATION_UNAVAILABLE = Outcome(400, "invitation_unavailable")
INVALID = Outcome(400, "invalid_request")
NO_VISIT = Outcome(403, "support_ended")
REVISION_CHANGED = Outcome(409, "production_revision_changed")
INCIDENT_REVISION_CHANGED = Outcome(409, "incident_revision_changed")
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
    ("api/tenants/", "POST"): unscoped(
        "Opens a new workspace administered by the caller.",
        {
            "administrator": CREATED,
            "viewer": CREATED,
            "visit": Outcome(400, "platform_account_cannot_join"),
        },
        body(lambda _pair, _values: {"name": "Opened Workspace"}),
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
    ("api/forecast-email/one-click/<str:token>/", "POST"): unscoped(
        "The signed forecast token is scoped to its delivery.",
        every(Outcome(415, "unsupported_media_type")),
        empty_body,
    ),
    ("api/forecast-email/stop/", "POST"): unscoped(
        "The signed capability identifies one delivered forecast.",
        every(NOT_FOUND),
        body(lambda _pair, _values: {"token": "unknown-forecast"}),
    ),
    ("api/forecast-email/stop/preview/", "POST"): unscoped(
        "The signed capability identifies one delivered forecast.",
        every(NOT_FOUND),
        body(lambda _pair, _values: {"token": "unknown-forecast"}),
    ),
    ("api/email-refusals/", "POST"): unscoped(
        "The token is a capability for its bearer: tests/test_outreach.py.",
        every(NOT_FOUND),
        body(lambda _pair, _values: {"token": "unknown-refusal"}),
    ),
    ("api/email-refusals/preview/", "POST"): unscoped(
        "The token is a capability for its bearer: tests/test_outreach.py.",
        every(NOT_FOUND),
        body(lambda _pair, _values: {"token": "unknown-refusal"}),
    ),
    ("api/proof-requests/", "POST"): unscoped(
        "Intake accepts only visitor-provided details.", every(INVALID), empty_body
    ),
    ("api/proofs/view/", "POST"): unscoped(
        "The bearer can read only the released comparison.",
        every(Outcome(404, "proof_unavailable")),
        body(lambda _pair, _values: {"token": "unknown-proof"}),
    ),
    ("api/proofs/export/", "POST"): unscoped(
        "The bearer can download only the released comparison.",
        every(Outcome(404, "proof_unavailable")),
        body(lambda _pair, _values: {"token": "unknown-proof", "format": "html"}),
    ),
    ("api/feeds/<int:tenant_id>/portfolio.csv", "GET"): read(
        TENANT_SLOTS,
        Outcome(401, "feed_auth_invalid"),
    ),
    ("api/feeds/<int:tenant_id>/portfolio.xlsx", "GET"): read(
        TENANT_SLOTS,
        Outcome(401, "feed_auth_invalid"),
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
    ("api/installer/", "POST"): unscoped(
        "The bearer has access to one setup only.",
        every(NOT_FOUND),
        body(lambda _pair, _values: {"token": "inactive"}),
    ),
    (TENANT + "links/installer/", "POST"): write(
        {
            **TENANT_SLOTS,
            "body:/account": lambda objects: objects.connection_id,
            "body:/site": region,
        },
        body(
            lambda _pair, values: {
                "account": values["body:/account"],
                "revision": 4,
                "site": values["body:/site"],
            }
        ),
    ),
    (TENANT + "links/", "GET"): read(
        {**TENANT_SLOTS, "query:account": lambda objects: objects.connection_id},
        listing(lambda objects: {objects.connection_id}, "accounts"),
        build=query(lambda _pair, values: {"account": str(values["query:account"])}),
    ),
    (TENANT + "links/", "POST"): write(
        {
            **TENANT_SLOTS,
            "body:/account": lambda objects: objects.connection_id,
            "body:/choices/*/plant": plant,
        },
        body(
            lambda _pair, values: {
                "account": values["body:/account"],
                "action": "choose",
                "choices": [{"code": "NE=1", "plant": values["body:/choices/*/plant"]}],
                "revision": 3,
            }
        ),
    ),
    (TENANT + "feed-tokens/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.feed_token.pk}, "tokens"),
    ),
    (TENANT + "feed-tokens/", "POST"): write(
        TENANT_SLOTS,
        body(lambda _pair, _values: {"name": "Desk Excel"}),
        CREATED,
    ),
    (TENANT + "feed-tokens/<int:token_id>/", "DELETE"): write(
        {**TENANT_SLOTS, "path:token_id": lambda objects: objects.feed_token.pk},
        no_input,
        NO_CONTENT,
    ),
    (TENANT + "feed-tokens/<int:token_id>/rotate/", "POST"): write(
        {**TENANT_SLOTS, "path:token_id": lambda objects: objects.feed_token.pk},
        body(lambda _pair, _values: {"expected_generation": 1}),
    ),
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
    (TENANT + "unreachable-addresses/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.unreachable.pk}, "addresses"),
    ),
    (TENANT + "unreachable-addresses/<int:entry_id>/", "POST"): write(
        {**TENANT_SLOTS, "path:entry_id": lambda objects: objects.unreachable.pk},
        body(lambda _pair, _values: {"decision": "works"}),
        NO_CONTENT,
    ),
    (TENANT + "terms/", "POST"): write(
        TENANT_SLOTS,
        empty_body,
        {"administrator": INVALID, "viewer": INVALID, "visit": Outcome(403, "permission_denied")},
    ),
    (TENANT + "members/", "GET"): read(
        TENANT_SLOTS,
        listing(lambda objects: {objects.screens.admin.pk, objects.screens.viewer.pk}, "members"),
    ),
    (TENANT + "members/<int:user_id>/", "DELETE"): write(
        {**TENANT_SLOTS, "path:user_id": lambda objects: objects.screens.viewer.pk},
        no_input,
        NO_CONTENT,
        NO_CONTENT,
    ),
    (TENANT + "outage-acknowledgements/", "GET"): read(
        TENANT_SLOTS,
        Outcome(
            200,
            shows=lambda body: {row["incident_id"] for row in body["results"]},
            of=lambda objects: {
                objects.incident.pk,
                objects.partial_incident.pk,
            },
        ),
    ),
    (TENANT + "portfolio.csv", "GET"): read(TENANT_SLOTS, OK),
    (TENANT + "portfolio.xlsx", "GET"): read(TENANT_SLOTS, OK),
    (TENANT + "registered-plants/", "GET"): read(
        TENANT_SLOTS,
        OK,
        build=query(lambda _pair, _values: {"name": "solar"}),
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
    (REGION + "reminders/resume/", "POST"): write(
        region_slots(region),
        body(lambda _pair, _values: {"address": "recipient@example.test"}),
        {
            "administrator": NO_CONTENT,
            "viewer": NO_CONTENT,
            "visit": Outcome(403, "permission_denied"),
        },
        absent={
            "administrator": NOT_FOUND,
            "viewer": NOT_FOUND,
            "visit": Outcome(403, "permission_denied"),
        },
    ),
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
    (PLANT + "forecast/export/", "GET"): read(
        {**PLANT_SLOTS, "query:forecast_id": lambda objects: objects.issue.pk},
        Outcome(
            200,
            shows=lambda body: body["sheets"][0][0][0],
            of=lambda objects: f"{objects.screens.plant.name} · {objects.screens.tenant.name}",
        ),
        build=query(
            lambda pair, values: {
                "date": local_day(1).isoformat(),
                "forecast_id": str(values["query:forecast_id"]),
            }
        ),
        unknown=INVALID,
    ),
    (PLANT + "forecast/return-hours/", "GET"): read(
        {**PLANT_SLOTS, "query:forecast_id": lambda objects: objects.issue.pk},
        Outcome(200),
        build=query(
            lambda pair, values: {
                "date": local_day(1).isoformat(),
                "forecast_id": str(values["query:forecast_id"]),
            }
        ),
        unknown=INVALID,
    ),
    (PLANT + "panel-care/", "GET"): read(PLANT_SLOTS),
    (PLANT + "panel-care/", "PUT"): write(
        PLANT_SLOTS,
        body(
            lambda pair, _values: {
                "parameters_revision": pair.b.plant.parameters_revision,
                "panel_washing": "robot",
                "snow_clearing": "crew",
            }
        ),
    ),
    (PLANT + "forecast-interval/", "PUT"): write(
        PLANT_SLOTS,
        body(lambda _pair, _values: {"forecast_interval_minutes": 15}),
    ),
    (PLANT + "outages/price-stops/", "PUT"): write(
        PLANT_SLOTS,
        body(lambda _pair, _values: {"automatic": False}),
    ),
    (PLANT + "outage-candidates/", "GET"): read(
        PLANT_SLOTS,
        listing(lambda objects: {objects.screens.candidate.pk, objects.refused_stop.pk}),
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
    (CANDIDATE + "take-back/", "POST"): write(
        REFUSED_STOP_SLOTS,
        body(lambda pair, _values: {"expected_revision": pair.b.refused_stop.revision}),
    ),
    (PLANT + "outages/", "GET"): read(
        PLANT_SLOTS,
        listing(
            lambda objects: {
                objects.screens.outage.pk,
                objects.incident.pk,
                objects.partial_incident.pk,
            }
        ),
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
    (OUTAGE + "still-open/", "POST"): write(
        STILL_OPEN_SLOTS,
        body(
            lambda pair, values: {
                "expected_revision": PlantIncident.objects.values_list("revision", flat=True).get(
                    pk=pair.b.partial_incident.pk
                ),
                "question": "still_so",
                "previous_answer_id": values["body:/previous_answer_id"],
            }
        ),
        by_input={"body:/previous_answer_id": INCIDENT_REVISION_CHANGED},
    ),
    (OUTAGE + "acknowledge/", "POST"): write(
        INCIDENT_SLOTS,
        body(lambda pair, _values: {"expected_revision": _incident_revision(pair.b)}),
    ),
    (OUTAGE + "acknowledgements/", "GET"): read(
        INCIDENT_SLOTS,
        Outcome(
            200,
            shows=lambda body: body["incident_id"],
            of=lambda objects: objects.incident.pk,
        ),
    ),
    (PLANT + "export/", "GET"): read(
        PLANT_SLOTS, metered(_measured_in_plant_export), build=query(lambda _pair, _values: PERIOD)
    ),
    (PLANT + "error-cost/", "GET"): read(
        PLANT_SLOTS,
        metered(_measured_in_error_cost),
        build=query(lambda _pair, _values: {"month": "2026-11"}),
    ),
    (PLANT + "error-cost/export/", "GET"): read(
        PLANT_SLOTS,
        metered(_measured_in_error_cost_workbook),
        build=query(lambda _pair, _values: {"month": "2026-11"}),
    ),
    (PLANT + "performance/", "GET"): read(
        PLANT_SLOTS, metered(_measured_in_report), build=query(lambda _pair, _values: PERIOD)
    ),
    (PLANT + "performance/export/", "GET"): read(
        PLANT_SLOTS, metered(_measured_in_workbook), build=query(lambda _pair, _values: PERIOD)
    ),
    (PLANT + "filed-plan/", "GET"): read(
        PLANT_SLOTS,
        Outcome(
            200,
            shows=lambda body: body["recorded_by"],
            of=lambda objects: objects.screens.admin.get_full_name() or objects.screens.admin.email,
        ),
        build=query(lambda _pair, _values: {"date": local_day(-1).isoformat()}),
    ),
    (PLANT + "filed-plan/", "POST"): write(
        {**PLANT_SLOTS, "body:/copied_figure/forecast_id": lambda objects: objects.issue.pk},
        body(
            lambda _pair, values: (
                declaration(day=local_day(1))
                | {
                    "action": "copied_forecast",
                    "copied_figure": {
                        "forecast_id": values["body:/copied_figure/forecast_id"],
                        "figure_stamp": "a" * 16,
                        "copied_at": NOW.isoformat(),
                        "copied_from_trial": False,
                    },
                }
            )
        ),
        unknown=INVALID,
    ),
    (PLANT + "filed-plan/retract/", "POST"): write(
        PLANT_SLOTS,
        body(
            lambda _pair, _values: {
                "target_date": local_day(-1).isoformat(),
                "expected_revision": 1,
            }
        ),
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
    (PLANT + "inverters/", "GET"): read(PLANT_SLOTS),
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
    (PLANT + "production/imports/<int:job_id>/refused.xlsx", "GET"): read(IMPORT_SLOTS),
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
REFUSAL_CAPABILITY = "The token is a capability for its bearer: tests/test_outreach.py."
PROOF_CAPABILITY = "The token covers one released comparison. See tests/test_proof_requests.py."
INCIDENT_VALUES = (
    "/title",
    "/notes",
    "/starts_at",
    "/ends_at",
    "/stations_out/*",
)
PLANT_VALUES = (
    "/name",
    "/mount_other",
    "/seller_other",
    "/production_start",
    "/eic",
    "/eic_registered_name",
    "/scheme_ends_on",
    "/array_overrides/*/position",
    "/array_overrides/*/dc_share",
)
REMINDER_INPUTS = {
    "/recipients/*": ADDRESS,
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
        "/eic_registered_name": TEXT,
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
    TENANT + "outage-acknowledgements/",
    TENANT + "sites/",
    TENANT + "trash/regions/",
    REGION + "location-change-requests/",
    REGION + "plants/",
    PLANT + "outage-candidates/",
    PLANT + "outages/",
    OUTAGE + "acknowledgements/",
)
REPORTS = (PLANT + "performance/", PLANT + "performance/export/")
INCIDENT_FORM = _body(
    {pointer: _incident_value(pointer) for pointer in INCIDENT_VALUES}
    | {"/stations/inverter_station_count": AMOUNT}
)

# Inputs that name no record of any workspace, each with the reason it cannot reach another one.
NOT_REFERENCES: Mapping[tuple[str, str, str], str] = {
    **{(route, "GET", "query:page"): PAGE for route in PAGED},
    ("api/tenants/", "POST", "body:/name"): TEXT,
    ("api/feeds/<int:tenant_id>/portfolio.csv", "GET", "query:date"): TIME,
    ("api/feeds/<int:tenant_id>/portfolio.xlsx", "GET", "query:date"): TIME,
    ("api/installer/", "POST", "body:/token"): "A bearer token for one installation.",
    ("api/installer/", "POST", "body:/revision"): VERSION,
    ("api/installer/", "POST", "body:/host"): TEXT,
    ("api/installer/", "POST", "body:/deadline"): TIME,
    (TENANT + "links/installer/", "POST", "body:/revision"): VERSION,
    (
        TENANT + "links/installer/",
        "POST",
        "body:/email",
    ): "A service address supplied by the administrator.",
    (TENANT + "links/", "POST", "body:/revision"): VERSION,
    (TENANT + "links/", "POST", "body:/step"): AMOUNT,
    (TENANT + "links/", "POST", "body:/host"): TEXT,
    (
        TENANT + "links/",
        "POST",
        "body:/station",
    ): "Maker code scoped to an existing grant of this account.",
    (
        TENANT + "links/",
        "POST",
        "body:/choices/*/code",
    ): "The maker station code is scoped to this discovery.",
    (TENANT + "links/", "POST", "body:/deadline"): TIME,
    (TENANT + "feed-tokens/", "POST", "body:/name"): TEXT,
    (TENANT + "feed-tokens/<int:token_id>/rotate/", "POST", "body:/expected_generation"): VERSION,
    (TENANT + "portfolio.csv", "GET", "query:date"): TIME,
    (TENANT + "portfolio.xlsx", "GET", "query:date"): TIME,
    ("api/invitations/accept/", "POST", "body:/token"): CAPABILITY.format("acceptance"),
    ("api/invitations/preview/", "POST", "body:/token"): CAPABILITY.format("preview"),
    ("api/email-refusals/", "POST", "body:/token"): REFUSAL_CAPABILITY,
    ("api/forecast-email/stop/", "POST", "body:/token"): REFUSAL_CAPABILITY,
    ("api/forecast-email/stop/preview/", "POST", "body:/token"): REFUSAL_CAPABILITY,
    (
        "api/forecast-email/stop/",
        "POST",
        "body:/address",
    ): "Matches only an address of the signed delivery.",
    (
        REGION + "reminders/resume/",
        "POST",
        "body:/address",
    ): "Names only an address stopped for the requested plant.",
    (
        "api/email-refusals/",
        "POST",
        "body:/address",
    ): "refuses what its reader types; the answer is the same whether it stood on the mail",
    (
        "api/email-refusals/",
        "POST",
        "body:/choice",
    ): "The place of an address among the visible recipients of the token's own mail.",
    ("api/email-refusals/preview/", "POST", "body:/token"): REFUSAL_CAPABILITY,
    **_noted(
        "api/proof-requests/",
        "POST",
        _body(
            {
                "/capacity_mw": AMOUNT,
                "/company_name": TEXT,
                "/email": "A contact address. Intake looks up no accounts or memberships.",
                "/kvkk_notice_version": TIME,
                "/plant_eic": MARKET_CODE,
                "/plant_name": TEXT,
                "/province": TEXT,
                "/website": "A honeypot. Any value drops the submission.",
            }
        ),
    ),
    ("api/proofs/view/", "POST", "body:/token"): PROOF_CAPABILITY,
    ("api/proofs/export/", "POST", "body:/token"): PROOF_CAPABILITY,
    (CHANGE_REQUESTS + "<int:request_id>/approve/", "POST", "body:/review_fingerprint"): VERSION,
    (CHANGE_REQUESTS + "<int:request_id>/reject/", "POST", "body:/reason"): TEXT,
    (INVITATIONS, "POST", "body:/email"): INVITEE,
    (TENANT + "terms/", "POST", "body:/version"): VERSION,
    (TENANT + "registered-plants/", "GET", "query:name"): TEXT,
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
        PLANT + "forecast/export/",
        "GET",
        _query(
            {"date": TIME, "resolution_minutes": TIME, "expected_stamp": VERSION, "offer": VERSION}
        ),
    ),
    **_noted(
        PLANT + "forecast/return-hours/",
        "GET",
        _query(
            {"date": TIME, "resolution_minutes": TIME, "expected_stamp": VERSION, "return_at": TIME}
        ),
    ),
    **_noted(PLANT + "panel-care/", "PUT", _body({"/parameters_revision": VERSION})),
    **_noted(PLANT + "forecast-interval/", "PUT", _body({"/forecast_interval_minutes": TIME})),
    **_noted(
        CANDIDATE + "confirm/", "POST", INCIDENT_FORM | _body({"/expected_revision": VERSION})
    ),
    (CANDIDATE + "link/", "POST", "body:/expected_revision"): VERSION,
    **_noted(
        CANDIDATE + "reject/", "POST", _body({"/expected_revision": VERSION, "/reason": TEXT})
    ),
    (CANDIDATE + "take-back/", "POST", "body:/expected_revision"): VERSION,
    **_noted(
        PLANT + "outages/",
        "POST",
        INCIDENT_FORM
        | _body(
            {
                "/idempotency_key": KEY,
                "/further_periods/*/starts_at": TIME,
                "/further_periods/*/ends_at": TIME,
            }
        ),
    ),
    **_noted(OUTAGE, "PUT", INCIDENT_FORM | _body({"/expected_revision": VERSION})),
    (OUTAGE + "cancel/", "POST", "body:/expected_revision"): VERSION,
    **_noted(
        OUTAGE + "resolve/",
        "POST",
        _body({"/expected_revision": VERSION, "/ends_at": TIME, "/stations_back/*": STATION}),
    ),
    **_noted(
        OUTAGE + "still-open/",
        "POST",
        _body({"/expected_revision": VERSION, "/ends_at": TIME, "/stations/*": STATION}),
    ),
    (OUTAGE + "acknowledge/", "POST", "body:/expected_revision"): VERSION,
    (PLANT + "export/", "GET", "query:start_date"): TIME,
    (PLANT + "export/", "GET", "query:end_date"): TIME,
    (PLANT + "error-cost/", "GET", "query:month"): TIME,
    (PLANT + "error-cost/export/", "GET", "query:month"): TIME,
    **{
        (route, "GET", pointer): TIME
        for route in REPORTS
        for pointer in ("query:start_date", "query:end_date")
    },
    (PLANT + "filed-plan/", "GET", "query:date"): TIME,
    **_noted(
        PLANT + "filed-plan/",
        "POST",
        _body(
            {
                "/target_date": TIME,
                "/expected_revision": VERSION,
                "/declared_filed_at": TIME,
                "/hours/*/starts_at": TIME,
                "/hours/*/energy_mwh": AMOUNT,
                "/copied_figure/copied_at": TIME,
                "/copied_figure/figure_stamp": "Digest of the selected display.",
            }
        ),
    ),
    **_noted(
        PLANT + "filed-plan/retract/",
        "POST",
        _body({"/target_date": TIME, "/expected_revision": VERSION}),
    ),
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
        PLANT + "regime/",
        "POST",
        _body(
            {
                "/first_day": TIME,
                "/seller_other": TEXT,
                "/scheme_ends_on": TIME,
                "/purchase_start": TIME,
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
        _body({"/column": TEXT, "/light_column": TEXT, "/review_version": VERSION}),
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
    approve_region(operator, region.pk, clock.now, verified_market_code=False)
    plant.refresh_from_db()
    boundary = datetime.combine(first, datetime.min.time(), TIMEZONE).astimezone(UTC)
    hour = timedelta(hours=1)
    import_file(
        system,
        plant,
        [
            ObservationInput(at, at + hour, Decimal(str(round(20 * _sun(at), 3))))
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
    suspended = decide_review(operator, region.pk, "suspend", reason="Check readings")
    assert suspended
    approve_region(operator, region.pk, clock.now, verified_market_code=False)
    trash_region(access, system.tenant.pk, region.pk)
    restore_region(access, system.tenant.pk, region.pk)
    plant.refresh_from_db()
    return plant, system.member


LIVE_METER_DAYS = 4
LIVE_SETTLEMENT_MONTHS = 1


def sample_meter_horizon(patch: pytest.MonkeyPatch) -> None:
    shorten_meter_history(patch, days=LIVE_METER_DAYS, months=LIVE_SETTLEMENT_MONTHS)


def meter_horizon_sampled() -> bool:
    from pyracast.metering import market_calendar, requirements

    return vars(requirements)["horizon"] is not market_calendar.horizon


def sample_cold_entry(patch: pytest.MonkeyPatch) -> None:
    from pyracast.hosted_weather.plan import DAY, HistoryItem
    from pyracast.method_forecasts import weather_feed_planning
    from pyracast.openmeteo.series import Model

    entry = weather_feed_planning._entry

    @cache
    def sample(first: date, end: date, zone: ZoneInfo, opened: datetime) -> dict[HistoryItem, int]:
        # Keep the latest midnight pair and evening fallback on the live feed-delivery path;
        # older training days are seeded as a bulk backdrop by seed_older_weather_history.
        latest_midnight = end - 2 * DAY
        return {
            item: priority
            for item, priority in entry(first, end, zone, opened).items()
            if (run := item.run_time)
            and (
                (run.hour == 18 and run.date() == end - DAY)
                or (
                    run.date() == latest_midnight
                    and item.model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
                )
            )
        }

    patch.setattr(weather_feed_planning, "_entry", sample)


def seed_older_weather_history(now: datetime, *, extended: bool = False) -> None:
    from pyracast.openmeteo.series import Model

    ages = (*range(4, 51, 2), 82) if extended else range(4, 51, 2)
    end = MORNING.date()
    rows = []
    for age in ages:
        first_hour = datetime.combine(end - timedelta(days=age), time.min, UTC)
        samples = [_sun(first_hour + timedelta(hours=i)) for i in range(72)]
        for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL):
            rows.append(
                HostedRun(
                    model=model,
                    kind="single_run",
                    run_time=first_hour,
                    first_hour=first_hour,
                    hour_count=72,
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
                    wind_speed_10m=[3.0] * 72,
                    request={},
                    fetched_at=now,
                    sha256=hashlib.sha256(
                        json.dumps([model, first_hour.isoformat(), samples]).encode()
                    ).hexdigest(),
                )
            )
    seed_hosted_runs(rows)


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


def archived_realtime(plant: Plant, now: datetime, identity: int) -> None:
    from tests.support.job_states import seed_completed_meter_history
    from tests.support.meter_periods import snapshot_of

    jobs = list(
        EpiasCollectionJob.objects.filter(
            plant=plant,
            source_kind="realtime_generation",
            status="pending",
            target_date__lt=now.date() - timedelta(days=1),
        ).order_by("target_date")
    )
    assert jobs
    checks = MeterRequirement.objects.filter(
        pk__in=[job.requirement_id for job in jobs if job.requirement_id],
        status="pending",
    )
    seed_completed_meter_history(checks, now=now)
    sample = jobs[0]
    if meter_horizon_sampled():
        configuration = plant.current_configuration
        assert configuration is not None
        day = configuration.production_start
        extra = []
        while day < sample.target_date:
            extra.append(
                EpiasCollectionJob(
                    connection_id=sample.connection_id,
                    plant_id=sample.plant_id,
                    configuration_id=sample.configuration_id,
                    connection_revision=sample.connection_revision,
                    provider_plant=sample.provider_plant,
                    source_kind="realtime_generation",
                    target_date=day,
                    scheduled_for=sample.scheduled_for,
                    available_at=now,
                    status="succeeded",
                    attempts=1,
                )
            )
            day += timedelta(days=1)
        if extra:
            jobs.extend(EpiasCollectionJob.objects.bulk_create(extra))
    for job in jobs:
        assert job.provider_plant["id"] == identity
        start = datetime.combine(job.target_date, time.min, TIMEZONE)
        readings: list[dict[str, Any]] = []
        for hour in range(24):
            at = start + timedelta(hours=hour)
            value = str(round(_sun(at) * 60, 3))
            readings.append(
                {
                    "provider_timestamp": at.isoformat(),
                    "hour": f"{hour:02}:00",
                    "period_start": at.isoformat(),
                    "period_end": (at + timedelta(hours=1)).isoformat(),
                    "total_mwh": value,
                    "sun_mwh": value,
                }
            )
        snapshot_of(job, job.target_date, now, readings=readings)
    EpiasCollectionJob.objects.filter(pk__in=[job.pk for job in jobs]).update(
        status="succeeded", attempts=1
    )


def held_weather(first: date = FIRST_DAY, final: date | None = None) -> None:
    from pyracast.hosted_weather.capacity import lock_service
    from pyracast.hosted_weather.models import WeatherHistorySettings
    from pyracast.openmeteo.access import configured_access
    from tests.support.weather_accounts import seed_services

    seed_services()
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
    with transaction.atomic():
        lock_service("paid", configured_access())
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


def _serve_satellites(patch: pytest.MonkeyPatch) -> None:
    from tests.support.satellite import answer_satellite_requests, satellite_provider

    answer_satellite_requests(
        patch,
        satellite_provider(lambda _variable, stamp: _sun(stamp - timedelta(hours=1)) * 820),
    )


@dataclass
class _DeterministicUUID:
    next_id: int = 1

    def __call__(self) -> UUID:
        current = self.next_id
        self.next_id += 1
        return UUID(int=current, version=4)


WEATHER_ROTATIONS = ("_rollovers", "_admissions", "_progress_checks")


def control_run(patch: pytest.MonkeyPatch, clock: Clock) -> None:
    class RunTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(clock.now.timestamp(), tz)

    def now() -> datetime:
        return clock.now

    _serve_satellites(patch)
    # These histories hold no run of a weather centre, so that a correction would leave every
    # morning a reserve, which goes once its day is over.
    patch.setattr(issue, "SERVED", issue.SERVED[-1:])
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
        "notifications.runtime",
        "provider_retry",
    ):
        patch.setattr(f"pyracast.{module}.datetime", RunTime)
    for module in ("background.clock", "epias", "outbound"):
        patch.setattr(f"pyracast.{module}.time", SimpleNamespace(monotonic=clock.monotonic))
    for module in ("notifications.transmitting", "metering.official_schedules", "openmeteo.client"):
        patch.setattr(f"pyracast.{module}.monotonic", clock.monotonic)
    patch.setattr("django.middleware.csrf._get_new_csrf_string", lambda: "a" * 32)
    for name in WEATHER_ROTATIONS:
        patch.setattr(weather_history_reconcile, name, weather_history_reconcile._Rotation())
    patch.setattr(weather_history_reconcile._earlier_days_searches, "_until", {})
    identifier = _DeterministicUUID()

    patch.setattr("uuid.uuid4", identifier)
    for module in (
        "metering.market_directory",
        "metering.market_admission",
        "hosted_weather.coordination",
        "accounts.authorization",
    ):
        patch.setattr(f"pyracast.{module}.uuid4", identifier)
    for model, name in ((NotificationDelivery, "message_token"),):
        token = model._meta.get_field(name)
        patch.setitem(token.__dict__, "_get_default", identifier)
        patch.setattr(token, "default", identifier)


@dataclass(frozen=True)
class Attempt:
    endpoint: str
    identity: int | tuple[int, int] | None
    period: tuple[str, str] | None
    retry: bool
    at: datetime
    status: int
    page: int | None = None
    kind: str = ""
    attempt: int = 1
    opportunity: datetime | None = None
    outcome: str = ""


def encode_baseline(value: Any) -> Any:
    from pyracast.orchestration.waiting_steps import WaitingStep
    from pyracast.platform_admin.plan_steps import IssueAction

    if isinstance(value, WaitingStep):
        return {"__type__": "waiting_step", "value": value.value}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return {"__type__": "bytes", "value": b64encode(value).decode("ascii")}
    if isinstance(value, datetime):
        return {"__type__": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__type__": "date", "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, Attempt):
        return {
            "__type__": "attempt",
            "fields": {
                "endpoint": value.endpoint,
                "identity": encode_baseline(value.identity),
                "period": encode_baseline(value.period),
                "retry": value.retry,
                "at": encode_baseline(value.at),
                "status": value.status,
                "page": value.page,
                "kind": value.kind,
                "attempt": value.attempt,
                "opportunity": encode_baseline(value.opportunity),
                "outcome": value.outcome,
            },
        }
    if isinstance(value, IssueAction):
        return {
            "__type__": "issue_action",
            "label": str(value.label),
            "url": value.url,
            "since": encode_baseline(value.since),
        }
    if isinstance(value, tuple):
        return {"__type__": "tuple", "items": [encode_baseline(item) for item in value]}
    if isinstance(value, list):
        return [encode_baseline(item) for item in value]
    if isinstance(value, dict):
        if all(isinstance(k, str) and k != "__type__" for k in value):
            return {k: encode_baseline(v) for k, v in value.items()}
        return {
            "__type__": "dict",
            "items": [[encode_baseline(k), encode_baseline(v)] for k, v in value.items()],
        }
    raise TypeError(f"Unsupported baseline value: {type(value)!r}")


def decode_baseline(value: Any) -> Any:
    from pyracast.orchestration.waiting_steps import WaitingStep
    from pyracast.platform_admin.plan_steps import IssueAction

    if isinstance(value, list):
        return [decode_baseline(item) for item in value]
    if isinstance(value, dict):
        tag = value.get("__type__")
        if tag is None:
            return {k: decode_baseline(v) for k, v in value.items()}
        if tag == "waiting_step":
            return WaitingStep(value["value"])
        if tag == "bytes":
            return b64decode(value["value"].encode("ascii"))
        if tag == "datetime":
            return datetime.fromisoformat(value["value"])
        if tag == "date":
            return date.fromisoformat(value["value"])
        if tag == "decimal":
            return Decimal(value["value"])
        if tag == "attempt":
            return Attempt(**decode_baseline(value["fields"]))
        if tag == "issue_action":
            return IssueAction(value["label"], value["url"], decode_baseline(value["since"]))
        if tag == "tuple":
            return tuple(decode_baseline(item) for item in value["items"])
        if tag == "dict":
            return {decode_baseline(k): decode_baseline(v) for k, v in value["items"]}
        raise ValueError(f"Unknown baseline tag: {tag!r}")
    return value


def shared_baseline(
    name: str,
    build: Callable[[], dict[str, Any]],
    root: Path,
    worker_id: str,
) -> Callable[[], dict[str, Any]]:
    cached: dict[str, Any] | None = None

    def load() -> dict[str, Any]:
        nonlocal cached
        if cached is not None:
            return cached
        if worker_id == "master":
            cached = build()
            return cached
        data_path = root / f"workspace_isolation_{name}.json"
        lock_path = root / f"workspace_isolation_{name}.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                if data_path.is_file():
                    loaded = decode_baseline(json.loads(data_path.read_text(encoding="utf-8")))
                    assert isinstance(loaded, dict)
                    cached = loaded
                    return cached
                built = build()
                payload = json.dumps(encode_baseline(built))
                tmp_path = data_path.with_name(f"{data_path.name}.{os.getpid()}.tmp")
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, data_path)
                cached = built
                return cached
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return load


# Offsets from the first requested market hour, or an HTTP failure status.
type MarketReply = Mapping[int, float | None] | int


@dataclass(frozen=True)
class SettlementDownload:
    trigger: int
    plants: tuple[int, ...]
    at: datetime
    endpoint: str
    status: int
    items: int


type MarketScenario = Callable[[str, dict[str, Any], datetime], httpx.Response | None]


def changed_market(endpoint: str, body: dict[str, Any], now: datetime) -> httpx.Response | None:
    if now.date() < MORNING.date() + timedelta(days=3):
        return None
    unit = {"id": 841, "name": "Solar unit", "eic": "40W000000000841Z"}
    if endpoint == "power-plant-list-by-organization-id":
        return httpx.Response(200, json={"items": [{"id": 82, "eic": OTHER_CODE}]})
    if endpoint in ("uevcb-list-by-power-plant-id", "uevcb-list"):
        return httpx.Response(200, json={"items": [unit]})
    if endpoint == "organization-list":
        return httpx.Response(200, json={"items": [{"organizationId": 31}]})
    if endpoint == "uevcb-list-bulk":
        return httpx.Response(200, json={"items": [unit | {"orgId": 31}]})
    if endpoint == "dpp-first-version":
        start = datetime.fromisoformat(body["startDate"])
        rows = [
            {
                "date": (start + timedelta(hours=h)).isoformat(),
                "time": f"{h:02}:00",
                "gunes": 1.5,
                "toplam": 1.5,
                "organizationId": 31,
                "uevcbId": 841,
            }
            for h in range(24)
        ]
        return httpx.Response(200, json={"items": rows, "page": {**body["page"], "total": 24}})
    if endpoint == "powerplant-list":
        directory = {72: CODE, 83: OTHER_CODE}
    elif endpoint == "injection-quantity-powerplant-list":
        directory = {31: CODE, 22: OTHER_CODE}
    else:
        return None
    return httpx.Response(
        200,
        json={
            "items": [
                {"id": key, "eic": code, "name": f"Solar {key}", "shortName": str(key)}
                for key, code in directory.items()
            ]
        },
    )


@dataclass
class Market:
    clock: Clock
    opening: datetime = CONNECTION_TIME
    during: Callable[[], None] | None = None
    added: bool = False
    renamed: bool = False
    settlement_id: int | None = None
    calls: list[tuple[int | None, Attempt]] = field(default_factory=list)
    sign_ins: list[datetime] = field(default_factory=list)
    missing_unit: int | None = None
    schedule_calls: list[tuple[str, date, int | None, int | None, int]] = field(
        default_factory=list
    )
    settlement_downloads: list[SettlementDownload] = field(default_factory=list)
    scenario: MarketScenario | None = None
    plan_market: PlanMarket | None = None
    settlement_directory: Mapping[int, str] = field(default_factory=lambda: DIRECTORY.copy())
    replies: dict[tuple[str, int, date], MarketReply] = field(default_factory=dict)
    production_responses: list[bytes] = field(default_factory=list)

    def traffic_for(
        self, plant_id: int, identities: tuple[int, ...] = (71, 91, 701)
    ) -> dict[str, list[Attempt]]:
        directory = {"powerplant-list", "injection-quantity-powerplant-list"}
        relevant = [
            call
            for plant, call in self.calls
            if plant == plant_id or (plant is None and call.identity in identities)
        ]
        publications = [
            call
            for plant, call in self.calls
            if plant is None and call.kind == "collect_official_publication"
        ]
        schedules = [
            call
            for plant, call in self.calls
            if plant == plant_id and call.kind in ("discover_first_kgup", "collect_first_kgup")
        ]
        return {
            "directory": [
                call
                for plant, call in self.calls
                if plant == plant_id and call.endpoint in directory
            ],
            "periods": [
                call
                for call in relevant
                if call.kind == "acquire_meter_period" and call.period is not None
            ],
            "publications": publications,
            "schedules": schedules,
            "retries": [call for call in relevant if call.retry],
        }

    def schedule_response(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        endpoint = request.url.path.rsplit("/", 1)[1]
        day = date.fromisoformat(body["startDate"][:10])
        page = body.get("page", {"number": 1})
        unit = body.get("uevcbId")
        self.schedule_calls.append(
            (endpoint, day, body.get("organizationId"), unit, page["number"])
        )
        units = [{"id": n, "eic": f"40W000000000{n}Z", "name": "Solar"} for n in (841, 999)]
        if endpoint == "power-plant-list-by-organization-id":
            return httpx.Response(
                200, json={"items": [{"id": i, "eic": code} for i, code in DIRECTORY.items()]}
            )
        if endpoint == "uevcb-list-by-power-plant-id":
            return httpx.Response(
                200, json={"items": units if body["powerPlantId"] == 71 else units[:1]}
            )
        assert body["organizationId"] == 31
        if endpoint == "uevcb-list":
            return httpx.Response(200, json={"items": units})
        assert endpoint == "dpp-first-version"
        items = (
            []
            if unit == self.missing_unit
            else [
                {"date": body["startDate"], "time": f"{hour:02}:00", "toplam": 4, "gunes": 4}
                for hour in range(24)
            ]
        )
        return httpx.Response(200, json={"items": items, "page": {**page, "total": len(items)}})

    def respond(self, request: httpx.Request) -> httpx.Response:
        now = self.clock.now
        if str(request.url) == AUTH_URL:
            self.sign_ins.append(now)
            return httpx.Response(201, text=TICKET)
        endpoint = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content) if request.content else {}
        if endpoint == "mcp":
            return httpx.Response(200, json={"items": price_rows(body)})
        if endpoint == "system-marginal-price":
            return httpx.Response(200, json={"items": marginal_price_rows(body), "page": None})
        if endpoint == "system-direction":
            return httpx.Response(200, json={"items": direction_rows(body), "page": None})
        if self.plan_market is not None and endpoint not in (
            "powerplant-list",
            "injection-quantity-powerplant-list",
        ):
            return self.plan_market.respond(request, endpoint, body, now)
        identity = body.get("powerplantId" if endpoint == "injection-quantity" else "powerPlantId")
        period = (body["startDate"], body["endDate"]) if "endDate" in body else None
        scenario_answer = self.scenario(endpoint, body, now) if self.scenario else None
        if scenario_answer is not None:
            answer = scenario_answer
            outcome = "directory" if endpoint.endswith("powerplant-list") else "complete"
        else:
            answer, outcome = _market_answer(self, endpoint, identity, body)
        account = MarketAccount.objects.get(pk=1)
        assert account.work_id is not None
        assert account.lease_token is not None
        attempt = 1
        opportunity = None
        plant_id: int | None
        if account.kind == "refresh_market_directory":
            refresh = DirectoryRefresh.objects.get(pk=account.work_id)
            assert endpoint == (
                "powerplant-list"
                if refresh.scope == "realtime"
                else "injection-quantity-powerplant-list"
            )
            plant_id = None
            attempt = refresh.attempts
            if self.during:
                action, self.during = self.during, None
                action()
        elif account.kind == "collect_first_kgup":
            job_plan = OfficialScheduleJob.objects.select_related("mapping").get(pk=account.work_id)
            plant_id = job_plan.mapping.plant_id
            attempt = job_plan.attempts
        elif account.kind == "discover_first_kgup":
            discovery = ScheduleDiscoveryJob.objects.select_related(
                "connection_revision__connection"
            ).get(pk=account.work_id)
            plant_id = discovery.connection_revision.connection.plant_id
            attempt = discovery.attempts
        elif account.kind == "collect_official_publication":
            request_row = OfficialRequest.objects.get(pk=account.work_id)
            if endpoint == "dpp-bulk":
                assert request_row.contract_version == "dpp_final_v1"
                assert request_row.target_date == datetime.fromisoformat(body["date"]).date()
            plant_id = None
            attempt = request_row.attempts
        else:
            assert account.kind == "acquire_meter_period"
            job = MeterRequirement.objects.select_related("period__collection").get(
                pk=account.work_id
            )
            assert job.period.collection.provider_plant_id == identity
            plant_id = None
            attempt = job.attempts
            opportunity = job.scheduled_for
        call = Attempt(
            endpoint,
            identity,
            period,
            attempt > 1,
            now,
            answer.status_code,
            page=body.get("page", {}).get("number"),
            kind=account.kind,
            attempt=attempt,
            opportunity=opportunity,
            outcome=outcome,
        )
        self.calls.append((plant_id, call))
        return answer


def _settlement_page(identity: int, body: dict[str, Any]) -> httpx.Response:
    start = datetime.fromisoformat(body["startDate"])
    end = datetime.fromisoformat(body["endDate"])
    total = (end - start) // timedelta(hours=1) + 1
    page = body["page"]
    first = (page["number"] - 1) * page["size"]
    rows = []
    for index in range(first, min(first + page["size"], total)):
        at = start + timedelta(hours=index)
        rows.append(
            {
                "date": at.isoformat(),
                "hour": at.hour,
                "powerplantId": identity,
                "total": round(_sun(at) * (59 if identity == 71 else 19), 3),
            }
        )
    return httpx.Response(200, json={"items": rows, "page": {**page, "total": total}})


def _market_answer(
    market: Market, endpoint: str, identity: int | None, body: dict[str, Any]
) -> tuple[httpx.Response, str]:
    if endpoint == "dpp-bulk":
        assert set(body) == {"date", "region", "uevcbIds"}
        assert body["region"] == "TR1"
        owners = {29: 17, 841: 31, 999: 31}
        items = [
            {
                "orgId": owners[unit],
                "uevcbId": unit,
                "uevcbName": f"Solar {unit}",
                "date": body["date"],
                "time": f"{hour:02}:00",
                "toplam": 7,
                "gunes": 7,
            }
            for unit in body["uevcbIds"]
            for hour in range(24)
        ]
        return httpx.Response(200, json={"items": items, "page": None}), "complete"
    if endpoint in (
        "powerplant-list",
        "injection-quantity-powerplant-list",
        "power-plant-list-by-organization-id",
    ):
        if endpoint == "powerplant-list":
            listing = dict(DIRECTORY)
            if market.added:
                listing[83] = "40W0000000000014"
        elif endpoint == "injection-quantity-powerplant-list":
            if market.settlement_id is not None:
                listing = {
                    market.settlement_id: CODE,
                    92: OTHER_CODE,
                    93: "40W0000000000014",
                }
            elif market.settlement_directory:
                listing = dict(market.settlement_directory)
            else:
                listing = {90567: "40W000000000788C"}
        else:
            listing = {90567: "40W000000000788C"}
        items = [
            {
                "id": i,
                "eic": code,
                "name": "Renamed" if i == 71 and market.renamed else f"Solar {i}",
                "shortName": str(i),
            }
            for i, code in listing.items()
        ]
        return httpx.Response(200, json={"items": items}), "directory"
    if endpoint == "uevcb-list":
        org = body.get("organizationId")
        units = (
            {
                17: [{"id": 29, "eic": "40W0123456789ABC", "name": "Solar 29"}],
                31: [{"id": 841, "eic": "40W000000000841Z", "name": "Solar 841"}],
            }.get(org, [])
            if isinstance(org, int)
            else []
        )
        return httpx.Response(200, json={"items": units}), "directory"
    if endpoint == "uevcb-list-by-power-plant-id":
        # No organization lists this unit, so a link search ends unmatched.
        unlinked = {"id": 788, "eic": "40W000000000788C", "name": "Solar 788"}
        return httpx.Response(200, json={"items": [unlinked]}), "directory"
    if endpoint == "organization-list":
        return (
            httpx.Response(200, json={"items": [{"organizationId": 17}, {"organizationId": 31}]}),
            "directory",
        )
    if endpoint == "uevcb-list-bulk":
        return (
            httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 29, "eic": "40W0123456789ABC", "name": "Solar 29", "orgId": 17},
                        {"id": 841, "eic": "40W000000000841Z", "name": "Solar 841", "orgId": 31},
                    ]
                },
            ),
            "directory",
        )
    if endpoint == "dpp-first-version":
        start = datetime.fromisoformat(body["startDate"])
        rows = [
            {
                "date": (start + timedelta(hours=hour)).isoformat(),
                "time": f"{hour:02}:00",
                "gunes": 4,
                "toplam": 4,
                "organizationId": body["organizationId"],
                "uevcbId": body["uevcbId"],
            }
            for hour in range(24)
        ]
        page = body.get("page", {"number": 1, "size": 24})
        return httpx.Response(200, json={"items": rows, "page": {**page, "total": 24}}), "complete"
    assert endpoint in ("realtime-generation", "injection-quantity")
    settlement = endpoint == "injection-quantity"
    assert identity is not None
    allowed = (
        {*market.settlement_directory, 31, 22, 91, 92, 93, 94}
        if settlement
        else {*DIRECTORY, 72, 83}
    )
    assert identity in allowed
    first = datetime.fromisoformat(body["startDate"])
    last = datetime.fromisoformat(body["endDate"])
    hours = (last - first) // timedelta(hours=1) + 1
    if not settlement:
        assert last == first + timedelta(hours=23)
    reply = market.replies.get((endpoint, identity, first.date()))
    if reply is None:
        if settlement:
            return _settlement_page(identity, body), "complete"
        reply = _realtime_reply(identity, first, market.clock.now, market.opening)
    if isinstance(reply, int):
        return httpx.Response(reply), f"http_{reply}"
    page = body["page"]
    size = page["size"]
    offset = (page["number"] - 1) * size
    readings = []
    for hour, value in sorted(reply.items())[offset : offset + size]:
        at = first + timedelta(hours=hour)
        readings.append(
            {
                "date": at.isoformat(),
                "hour": at.hour if settlement else at.strftime("%H:%M"),
                "powerplantId" if settlement else "powerPlantId": identity,
                "total": value,
                "sun": value,
            }
        )
    total = None if settlement and not reply else len(reply)
    result = {"items": readings, "page": {**page, "total": total}}
    complete = len(reply) == hours and None not in reply.values()
    outcome = "complete" if complete else "partial" if reply else "empty"
    return httpx.Response(200, json=result), outcome


def _realtime_reply(
    identity: int, first: datetime, now: datetime, opening: datetime = CONNECTION_TIME
) -> MarketReply:
    if identity == 71 and first.date() == MORNING.date() - timedelta(days=1) and now == opening:
        return 503
    age = (MORNING.date() - first.date()).days
    incomplete = (identity == 82 and (age <= 8 or age == 90)) or identity == 83
    return {
        hour: round(_sun(first + timedelta(hours=hour)) * (60 if identity in (71, 72) else 20), 3)
        for hour in range(24)
        if not incomplete or hour != 11
    }


@contextmanager
def copied_history(
    market: Market,
    *,
    provider: EpiasClient | None = None,
    applicants: Iterable[Applicant] = (),
    weather_calls: list[tuple[object, ...]] | None = None,
    clients: Iterable[Client] = (),
) -> Iterator[None]:
    # Forked branches need real commits and fresh worker connections. A savepoint cannot
    # isolate them. PostgreSQL requires an idle source database while copying it.
    source = connection.settings_dict["NAME"]
    assert source.startswith("test_")
    name = f"{source.removeprefix('test_')[:24]}_history_{uuid4().hex[:16]}"
    target = sql.Identifier(name)
    prior_weather = list(weather_calls) if weather_calls is not None else None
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
                patch.setattr(market, "during", market.during)
                patch.setattr(market, "added", market.added)
                patch.setattr(market, "renamed", market.renamed)
                patch.setattr(market, "settlement_id", market.settlement_id)
                patch.setattr(market, "calls", market.calls.copy())
                patch.setattr(market, "sign_ins", market.sign_ins.copy())
                patch.setattr(market, "settlement_downloads", market.settlement_downloads.copy())
                patch.setattr(market, "scenario", market.scenario)
                patch.setattr(market, "plan_market", market.plan_market)
                patch.setattr(market, "settlement_directory", dict(market.settlement_directory))
                patch.setattr(market, "replies", market.replies.copy())
                patch.setattr(market, "production_responses", market.production_responses.copy())
                patch.setattr(mail, "outbox", mail.outbox.copy())
                if provider is not None:
                    patch.setattr(provider, "_ticket", provider._ticket)
                    patch.setattr(provider, "_ticket_expires", provider._ticket_expires)
                    patch.setattr(provider, "_sign_in_pause", provider._sign_in_pause)
                    patch.setattr(provider, "_sign_in_after", provider._sign_in_after)
                for space in applicants:
                    patch.setattr(space, "responses", space.responses.copy())
                    patch.setattr(space.client, "cookies", deepcopy(space.client.cookies))
                for client in clients:
                    patch.setattr(client, "cookies", deepcopy(client.cookies))
                if isinstance(uuid.uuid4, _DeterministicUUID):
                    patch.setattr(uuid.uuid4, "next_id", uuid.uuid4.next_id)
                for rotation in WEATHER_ROTATIONS:
                    patch.setattr(
                        weather_history_reconcile,
                        rotation,
                        deepcopy(getattr(weather_history_reconcile, rotation)),
                    )
                patch.setattr(
                    weather_history_reconcile,
                    "_earlier_days_searches",
                    deepcopy(weather_history_reconcile._earlier_days_searches),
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
                caches["throttle"].clear()
                yield
        finally:
            caches["throttle"].clear()
            if weather_calls is not None and prior_weather is not None:
                weather_calls[:] = prior_weather
            connections.close_all()
            cursor.execute(sql.SQL("DROP DATABASE {}").format(target))


def _run_queued(
    broker: StubBroker,
    actors: Mapping[str, QueueActor[[int], None]],
    clock: Clock,
    seen: set[int],
) -> list[str]:
    work: list[str] = []
    for queue in broker.queues.values():
        while not queue.empty():
            message = Message.decode(queue.get_nowait())
            if message.actor_name == METER_ACQUISITION.actor:
                assert message.args[0] not in seen
                seen.add(message.args[0])
                assert len(seen) <= 3 * 105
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
            # The clock stands still while work drains, so a minute's pause ends here.
            MarketAccount.objects.filter(
                provider_pause_until=clock.now.astimezone(UTC) + OUTAGE_PAUSE
            ).update(provider_pause_until=None)
            if message.actor_name == METER_ACQUISITION.actor:
                finished_bg = MeterRequirement.objects.filter(
                    pk=message.args[0], background=True
                ).exists()
                next_work = leading_unpaused(clock.now, extra_live_due=morning_opportunity_open)
                if (
                    next_work is not None
                    and (finished_bg or next_work.kind != METER or next_work.priority < 5)
                    and (chosen := reserve(clock.now, extra_live_due=morning_opportunity_open))
                ):
                    kind, work_id = chosen
                    actors[kind].send(work_id)
            queue.task_done()
            work.append(message.actor_name)
            if queue.empty() and message.actor_name in (METERING.actor, METER_ACQUISITION.actor):
                allow_background = background_projections_allowed(
                    clock.now, extra_live_due=morning_opportunity_open
                )
                for job_id in pending_epias_ids(
                    clock.now,
                    limit=10,
                    include_background=allow_background,
                    classify=projection_priorities,
                ):
                    actors[METERING.actor].send(job_id)
    return work


def drain(clock: Clock) -> None:
    broker = StubBroker()
    actors = register_actors(broker)
    # Up to three 90-day feeds plus monthly settlement can run at one clock tick.
    seen: set[int] = set()
    for _ in range(150):
        assert not dispatch_cycle(actors, clock.now)
        work = _run_queued(broker, actors, clock, seen)
        if not work:
            reservation = reserve(clock.now)
            assert reservation is None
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
            timezone.now(),
            verified_market_code=reviewed_market_code(self.plant),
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

    def enter_older_days(self, first: date, *, exclude_day: date | None = None) -> None:
        from pyracast.metering import market_calendar

        # Keep the overlapping recent days, completed settlement month, partial response
        # and retry on the live meter path; enter only the uncollected gap days.
        settled = market_calendar.completed_months(MORNING.date(), LIVE_SETTLEMENT_MONTHS)
        start = datetime.combine(first, time.min, TIMEZONE)
        hours = ((MORNING.date() - first).days - LIVE_METER_DAYS) * 24
        configuration = self.plant.current_configuration_id
        assert configuration is not None
        starts = [
            at
            for i in range(hours)
            if (local_day := (at := start + timedelta(hours=i)).astimezone(TIMEZONE).date())
            != exclude_day
            and not any(month_start <= local_day <= month_end for month_start, month_end in settled)
        ]
        for batch in batched(starts, 31 * 24, strict=False):
            selected = list(batch)
            result = change_production(
                Member(self.member),
                self.tenant.pk,
                self.plant.region_id,
                self.plant.pk,
                configuration_id=configuration,
                unit="MWh",
                changes=[edit(at, round(_sun(at) * 60, 3)) for at in selected],
            )
            assert result["created"] == len(selected)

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


def _revert_neighbor_correction(space: Applicant) -> None:
    row = ProductionObservation.objects.filter(plant=space.plant).latest("pk")
    assert row.measurement_basis == "ac_generation"
    change_production(
        Member(space.member),
        space.tenant.pk,
        space.plant.region_id,
        space.plant.pk,
        configuration_id=row.configuration_id,
        unit="MWh",
        changes=[
            edit(
                row.starts_at,
                0,
                action="revert",
                revision_id=row.pk,
                expected_revert_token=revert_token(space.plant, row.starts_at),
            )
        ],
    )
    assert ProductionObservation.objects.filter(plant=space.plant, is_reverted=True).exists()


def _meter_replies(market: Market, link: EpiasConnection, index: int, day: date) -> None:
    first = day.replace(day=1)
    offset = (day.day - 1) * 24
    settled: dict[int, float | None] = {}
    realtime: dict[int, float | None] = {}
    if index in (6, 54):
        start = datetime.combine(first, time.min, TIMEZONE)
        settled = {h: round(_sun(start + timedelta(hours=h)) * 20, 3) for h in range(day.day * 24)}
        value = 1.5 if index == 6 else 2.25
        settled.update(dict.fromkeys(range(offset, offset + 24), value))
        realtime = dict.fromkeys(range(24), value - 0.3)
    elif index == 8:
        settled = {offset: 0, offset + 1: None}
        realtime = {0: 0, 1: None}
    assert link.settlement_plant_id is not None
    market.replies["injection-quantity", link.settlement_plant_id, first] = settled
    market.replies["realtime-generation", link.provider_plant_id, day] = realtime


def reconcile_directory_at(now: datetime) -> None:
    from pyracast.metering.directory_reconcile import reconcile_market_directory
    from pyracast.metering.market_directory import run_market_directory_refresh
    from pyracast.metering.market_priority import DIRECTORY

    reconcile_market_directory(now)
    while (work := reserve(now, DIRECTORY)) is not None:
        assert run_market_directory_refresh(work[1], now=now, require_reservation=True)
        reconcile_market_directory(now)


def collect_meter_editions(market: Market, index: int, a: Applicant, b: Applicant | None) -> None:
    from pyracast.metering.market_directory import request_directory_refresh

    now = market.clock.now
    day = now.date().replace(day=1) - timedelta(days=1)
    if index == 6:
        market.settlement_directory = {701: CODE, 802: OTHER_CODE}
        if b is not None:
            assert b.plant.current_configuration_id is not None
            replace_rows(
                PlantConfiguration.objects.filter(pk=b.plant.current_configuration_id),
                measurement_basis="ac_generation",
            )
        request_directory_refresh([DirectoryScope.SETTLEMENT], now)
        reconcile_directory_at(now)
    if b is not None and index == 8:
        _revert_neighbor_correction(b)
    spaces = [a, b] if b is not None else [a]
    links: list[tuple[Applicant, EpiasConnection, PlantConfiguration]] = []
    for space in spaces:
        link = EpiasConnection.objects.select_related("plant__current_configuration").get(
            plant=space.plant
        )
        config = link.plant.current_configuration
        assert config is not None
        _meter_replies(market, link, index, day)
        deadline = now + timedelta(hours=1)
        if index != 6:
            job_for(
                link,
                config,
                "settlement_injection",
                day.replace(day=1),
                now,
                period_end_day=day,
                retry_until=deadline,
            )
        job_for(link, config, "realtime_generation", day, now, retry_until=deadline)
        if space is b and index == 8:
            failure_day = day - timedelta(days=1)
            market.replies["realtime-generation", link.provider_plant_id, failure_day] = 503
            job_for(link, config, "realtime_generation", failure_day, now, retry_until=deadline)
        links.append((space, link, config))
    drain(market.clock)
    for _, link, config in links:
        editions = EpiasSnapshot.objects.filter(connection=link, target_date=day, available_at=now)
        if index in (6, 54):
            expected_products = {
                (kind, True) for kind in ("settlement_injection", "realtime_generation")
            }
            if config.measurement_basis == "net_export":
                expected_projected = (
                    {("settlement_injection", True)} if index == 54 else expected_products
                )
                assert set(editions.values_list("source_kind", "complete")) == expected_projected
                if index == 54:
                    assert EpiasCollectionJob.objects.filter(
                        connection=link,
                        source_kind="realtime_generation",
                        target_date=day,
                        status="pending",
                    ).exists()
            else:
                assert not editions.exists()
            assert link.settlement_plant_id is not None
            assert (
                set(
                    MeterEdition.objects.filter(
                        provider_identifier__in=(
                            link.provider_plant_id,
                            link.settlement_plant_id,
                        ),
                        wire_end_day=day,
                    ).values_list("product", "period_complete")
                )
                == expected_products
            )
        else:
            assert not editions.exists()
            assert (
                MeterReceipt.objects.filter(
                    outcome="quarantined_destructive", recorded_at=now
                ).count()
                >= 2
            )
    market.production_responses.append(a.responses_for_day(day)["production/"])


def applicant(label: str, code: str, start: date, *, display_name: str | None = None) -> Applicant:
    user = User.objects.create(
        username=label, email=f"{label}@example.com", date_joined=timezone.now()
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    tenant = Tenant.objects.create(name=display_name or label)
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
            "name": display_name or label,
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


def directory_digests() -> dict[tuple[str, str], str]:
    tables = {
        model._meta.db_table
        for model in (
            DirectoryContent,
            DirectoryEntry,
            DirectoryEdition,
            DirectoryHead,
            DirectoryRefresh,
            DirectoryNameNotice,
        )
    }
    return {key: value for key, value in database_fingerprint().items() if key[0] in tables}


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
            MeterRequest,
            MeterSend,
            MeterReceipt,
            MeterEdition,
            MeterPublication,
            MeterWithdrawal,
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


_SUBJECTS: dict[str, Table] = {
    OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED: WorkspaceAdminChange,
    OutboundMailKind.WORKSPACE_ADMIN_RELEASED: WorkspaceAdminChange,
    OutboundMailKind.ZERO_PRICE_HOURS: Plant,
    OutboundMailKind.FIRST_EMAIL_STEP: Tenant,
    OutboundMailKind.ADDRESS_UNREACHABLE: Tenant,
}


def _workspace_mail(a: Applicant, row: Record, selected: dict[Table, set[int]]) -> bool:
    kind = row["kind"]
    if kind in PLANT_NOTICE_MAIL:
        return (
            row["tenant_id"] == a.tenant.pk
            or row["audit_event_id"] in selected.get(AuditEvent, ())
            or row["plant_id"] in selected.get(Plant, ())
        )
    if subject := _SUBJECTS.get(kind):
        return int(row["context"]["subject_id"]) in selected.get(subject, ())
    if kind == OutboundMailKind.WORKSPACE_INVITATION:
        return row["invitation_id"] in selected.get(WorkspaceInvitation, ())
    return False


def _workspace_rows(a: Applicant) -> Rows:
    roots = (a.tenant, a.plant.region, a.plant)
    selected: dict[Table, set[int]] = {type(obj): {obj.pk} for obj in roots}
    rows: Rows = {}
    with connection.cursor() as cursor:
        for model in apps.get_models():
            if (
                not model._meta.managed
                or model._meta.proxy
                or (not _references(model) and model not in selected and model is not User)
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
                if model is OutboundMail:
                    owned = _workspace_mail(a, record, selected)
                else:
                    owned = any(
                        record[column] in selected.get(target, ())
                        for column, target in references.items()
                    )
                if owned:
                    selected.setdefault(model, set()).add(key)
                    pending = True
    # Members are endpoints. Following a person back to memberships crosses workspaces.
    selected[User] = {row["user_id"] for row in rows[Membership] if row["tenant_id"] == a.tenant.pk}
    return {
        model: [row for row in rows[model] if row[_primary_key(model)] in keys]
        for model, keys in selected.items()
    }


@dataclass
class Comparison:
    operator: User
    rows: Rows
    identifiers: dict[str, int] = field(default_factory=dict)
    digests: dict[str, int] = field(default_factory=dict)
    ranks: dict[Table, dict[int, int]] = field(init=False)

    def __post_init__(self) -> None:
        self.ranks = {
            model: {row[_primary_key(model)]: index for index, row in enumerate(records, 1)}
            for model, records in self.rows.items()
        }

        publications = {
            row["meter_publication_id"]
            for row in self.rows.get(EpiasSnapshot, [])
            if row["meter_publication_id"] is not None
        }
        self.ranks[MeterPublication] = {pk: i for i, pk in enumerate(sorted(publications), 1)}
        notices = MeterWithdrawal.objects.filter(
            edition__publication__pk__in=publications
        ).order_by("pk")
        self.ranks[MeterWithdrawal] = {row.pk: i for i, row in enumerate(notices, 1)}

    def rank(self, model: Table, key: int) -> int:
        assert key in self.ranks.get(model, {}), (model, key)
        return self.ranks[model][key]

    def response(self, body: bytes) -> bytes:
        tables: dict[bytes, Table] = {
            b'"tenant_id":': Tenant,
            b'"region_id":': Region,
            b'"plant_id":': Plant,
            b'"configuration_id":': PlantConfiguration,
            b'"configuration":{"id":': PlantConfiguration,
            b'"forecast_id":': MethodIssue,
        }

        def identifier(match: re.Match[bytes]) -> bytes:
            prefix = match[1]
            return prefix + str(self.rank(tables[prefix], int(match[2]))).encode()

        fields = b"|".join(map(re.escape, tables))
        return re.sub(rb"(" + fields + rb")(\d+)", identifier, body)

    def workbook(self, content: bytes) -> dict[str, str]:
        # Compare every package part, including literal cells, formats and document properties.
        with ZipFile(BytesIO(content)) as archive:
            return {
                name: (
                    b64encode(raw).decode("ascii")
                    if name.startswith("xl/media/")
                    else self.text(raw.decode())
                )
                for name in archive.namelist()
                for raw in (archive.read(name),)
            }

    def text(self, text: str) -> str:
        def identifier(match: re.Match[str]) -> str:
            key = str(UUID(match[0]))
            return f"uuid-{self.identifiers.setdefault(key, len(self.identifiers) + 1)}"

        def tag(match: re.Match[str]) -> str:
            tenant, region = match.groups()
            return f"(#{self.rank(Tenant, int(tenant))}/#{self.rank(Region, int(region))})"

        def stem(match: re.Match[str]) -> str:
            tenant, workspace, region = match.groups()
            owner = self.rank(Tenant, int(tenant))
            return f"pyracast-w{owner}-{workspace}-p{self.rank(Region, int(region))}-"

        def number(match: re.Match[str]) -> str:
            key = int(match[1])
            ranks = {
                table[key] for table in (self.ranks[Tenant], self.ranks[Region]) if key in table
            }
            assert len(ranks) == 1, (key, ranks)
            return f"(#{ranks.pop()})"

        text = re.sub(r"\(#(\d+)/#(\d+)\)", tag, text)
        text = re.sub(r"pyracast-w(\d+)-([a-z0-9-]+)-p(\d+)-(?=[a-z0-9])", stem, text)
        text = re.sub(r"\(#(\d+)\)", number, text)
        paths = {"/app/w/": Tenant, "/plants/": Region, "/proposals/": PlantCodeProposal}

        def link(match: re.Match[str]) -> str:
            return match[1] + str(self.rank(paths[match[1]], int(match[2])))

        text = re.sub(r"(/app/w/|/plants/|/proposals/)(\d+)(?=/)", link, text)
        text = re.sub(
            r"(/app/stop-forecast-emails/#token=[\da-f-]{36}):[\w-]+", r"\1:<signature>", text
        )
        return re.sub(
            r"\b[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}\b", identifier, text
        )

    def _digest(self, value: str, *, prefix: str = "") -> str:
        raw = value.removeprefix(prefix) if prefix else value
        assert re.fullmatch(r"[\da-f]{64}", raw) or (
            prefix == "auto-" and re.fullmatch(r"[\da-f]{16,64}", raw)
        ), value
        return f"{prefix}digest-{self.digests.setdefault(value, len(self.digests) + 1)}"

    def _embedded(self, model: Table, row: Record) -> None:
        target: Table
        if model is MethodIssue:
            manifest = row["inputs"]
            if "meter_evidence_id_cutoff" in manifest:
                manifest["meter_evidence_id_cutoff"] = self.rank(
                    EpiasMeterEvidence, manifest["meter_evidence_id_cutoff"]
                )
            for key, target in (
                ("meter_snapshot_ids", EpiasSnapshot),
                ("meter_withdrawal_ids", MeterWithdrawal),
                ("incident_revision_ids", IncidentRevision),
            ):
                if key in manifest:
                    manifest[key] = [self.rank(target, pk) for pk in manifest[key]]
            if clock := manifest.get("provisional_clock"):
                clock["connection"] = self.rank(EpiasConnection, clock["connection"])
                for key in ("suspect", "applied", "readings"):
                    for span in clock.get(key, ()):
                        span[2] = self.rank(EpiasSnapshot, span[2])
            for payload in (row["payloads"] or {}).values():
                configuration = payload["configuration"]
                configuration["id"] = self.rank(PlantConfiguration, configuration["id"])
        if model is PlantMethodFacts:
            # Two points fetch side by side; here one waits its second between requests on the
            # clock of both, so only the minute is the plant's own.
            row["recorded_at"] = row["recorded_at"][: len("2026-01-01T00:00")]
        if model is NotificationDelivery and row["prepared_message"]:
            message = row["prepared_message"]
            if message["format"] == "plain":
                return
            if "attachment_base64" in message:
                message["attachment_base64"] = {
                    name: part.encode().hex()
                    for name, part in self.workbook(b64decode(message["attachment_base64"])).items()
                }
            context = message["report_context"]
            context["tenant_id"] = self.rank(Tenant, context["tenant_id"])
            context["region_id"] = self.rank(Region, context["region_id"])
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
        if (
            model is AuditEvent
            and (market := row["details"].get("market_code"))
            and "proposal_id" in market
        ):
            market["proposal_id"] = self.rank(PlantCodeProposal, market["proposal_id"])
        if model is PlantEvent:
            details = row["details"]
            for key, target in (
                ("configuration_id", PlantConfiguration),
                ("proposal_id", PlantCodeProposal),
                ("mapping_id", OfficialScheduleMapping),
                ("accepted_by", User),
                ("restored_from", PlantCodeProposal),
            ):
                if details.get(key) is not None:
                    details[key] = self.rank(target, details[key])
        if model is AuditEvent:
            details = row["details"]
            for key, target in (
                ("interrupted_proposal_id", PlantCodeProposal),
                ("acceptance_source_id", PlantCodeProposal),
                ("request_id", RegionLocationChangeRequest),
            ):
                if details.get(key) is not None:
                    details[key] = self.rank(target, details[key])
        if model is OutboundMail:
            if row["tenant_id"] is not None:
                row["tenant_id"] = self.rank(Tenant, row["tenant_id"])
            if subject := _SUBJECTS.get(row["kind"]):
                row["context"]["subject_id"] = str(
                    self.rank(subject, int(row["context"]["subject_id"]))
                )

    def snapshot(self) -> dict[str, list[Record]]:
        result = {}
        identities = (
            "provider",
            "source_kind",
            "eic",
            "provider_plant_id",
            "timezone_name",
            "public_scope_key",
            "contract_version",
        )
        feeds = {row[0]: row[1:] for row in MeterCollection.objects.values_list("pk", *identities)}
        checks = {
            pk: (feeds[feed], start.isoformat(), end.isoformat(), key)
            for pk, feed, start, end, key in MeterRequirement.objects.values_list(
                "pk",
                "period__collection_id",
                "period__period_start",
                "period__period_end",
                "check_key",
            )
        }
        receipts = {
            pk: (
                outcome,
                product,
                provider_id,
                start.isoformat() if start else None,
                end.isoformat() if end else None,
                sha,
            )
            for pk, outcome, product, provider_id, start, end, sha in (
                MeterReceipt.objects.values_list(
                    "pk",
                    "outcome",
                    "edition__product",
                    "edition__provider_identifier",
                    "edition__wire_start_day",
                    "edition__wire_end_day",
                    "edition__content_sha256",
                )
            )
        }
        for model, records in sorted(self.rows.items(), key=lambda pair: pair[0]._meta.label):
            pk = _primary_key(model)
            for row in records:
                self._embedded(model, row)
                row[pk] = self.rank(model, row[pk])
                for column, target in _references(model).items():
                    value = row[column]
                    if value is None or target in (HostedRun, HostedRunRecheck):
                        continue
                    if target is MeterCollection:
                        row[column] = feeds[value]
                    elif target is MeterRequirement:
                        row[column] = checks[value]
                    elif target is MeterReceipt:
                        row[column] = receipts[value]
                    elif target is DirectoryEdition:
                        row[column] = DirectoryEdition.objects.values_list(
                            "scope", "content__content_sha256"
                        ).get(pk=value)
                    elif target is OfficialEdition:
                        row[column] = OfficialEdition.objects.values_list(
                            "scope_key", "content_sha256"
                        ).get(pk=value)
                    elif target is OfficialResource:
                        row[column] = OfficialResource.objects.values_list(
                            "provider", "market_zone", "contract_version", "uevcb_eic"
                        ).get(pk=value)
                    elif target is User and value == self.operator.pk:
                        row[column] = "operator"
                    else:
                        row[column] = self.rank(target, value)
            result[model._meta.label] = json.loads(self.text(json.dumps(records, sort_keys=True)))
        return result


def comparison_for(a: Applicant, operator: User) -> Comparison:
    return Comparison(operator, _workspace_rows(a))


def retained_market_rows() -> str:
    from django.contrib.admin.models import LogEntry
    from django.core.serializers.json import DjangoJSONEncoder

    from pyracast.deletion_record import deletion_records
    from pyracast.metering.models import (
        MeterIncident,
        MeterPeriod,
        MeterTransmission,
    )

    rows = {
        model._meta.label: list(model.objects.order_by("pk").values())
        for model in (
            MeterCollection,
            MeterPeriod,
            MeterRequirement,
            MeterTransmission,
            MeterIncident,
        )
    }
    # A purge leaves its own record here and nothing else.
    log = LogEntry.objects.exclude(pk__in=deletion_records().order_by().values("pk"))
    return json.dumps(
        rows | {LogEntry._meta.label: list(log.order_by("pk").values())},
        cls=DjangoJSONEncoder,
        sort_keys=True,
    )


def _withdrawal_neighbour(patch: pytest.MonkeyPatch, run: HostedRun, now: datetime) -> Plant:
    from pyracast.accounts.authorization import Platform
    from pyracast.method_forecasts.inputs import current_site_location_change_id
    from pyracast.method_forecasts.retrospective import latest_facts
    from pyracast.plants.approval import ReviewSnapshot, mark_location_error
    from pyracast.regions.operations import correct_location
    from tests.support.method_issues import HISTORY_FROM, neutral_plant
    from tests.support.retrospective import held_issue

    with patch.context() as neighbour:
        system, plant = neutral_plant(neighbour, label="Neighbour")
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
        approve_region(system.admin, region.pk, now, verified_market_code=False)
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
    from pyracast.plants.models import PlantFactsValidity, WithdrawalIssueImpact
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
    from pyracast.hosted_weather.models import HostedRunWithdrawal, WeatherPointSpend
    from pyracast.method_forecasts.status import export_inputs
    from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
    from pyracast.notifications.stops import forecast_stop_url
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
            "mail_and_workbook": before.replace(
                forecast_stop_url(delivery).encode(), b"<stop-url>"
            ),
            "repair": decision.replacement_state,
            "purchases": len(scenario.received),
        }


@transaction.atomic
def record_plan_receipt(snapshot: OfficialScheduleSnapshot) -> None:
    knowledge = record_knowledge(snapshot.mapping.plant_id)
    record_mapping_state(knowledge, snapshot.mapping)
    ScheduleReceipt.objects.create(
        knowledge=knowledge,
        mapping=snapshot.mapping,
        snapshot=snapshot,
        target_date=snapshot.target_date,
        retrieved_at=snapshot.retrieved_at,
        content_sha256=snapshot.content_sha256,
        completeness="complete",
        outcome="coherent",
        proof_kind="single_response",
    )


@dataclass
class PlanMarket:
    catalogue: MarketServer
    owner: int
    calls: list[tuple[int, str, str, datetime, bool, int]] = field(default_factory=list)

    def respond(
        self, request: httpx.Request, endpoint: str, body: dict[str, Any], now: datetime
    ) -> httpx.Response:
        account = MarketAccount.objects.get(pk=1)
        retry = False
        if account.kind == "collect_first_kgup" and account.work_id is not None:
            job = OfficialScheduleJob.objects.get(pk=account.work_id)
            assert job.mapping.plant_id == self.owner
            assert account.lease_token is not None
            retry = job.attempts > 1
        if endpoint == "dpp-first-version":
            day = body["startDate"][:10]
            noon = {841: 28, 851: 14}[body["uevcbId"]]
            items = [
                {
                    "date": f"{day}T{hour:02d}:00:00+03:00",
                    "time": f"{hour:02d}:00",
                    "gunes": noon if hour == 12 else 0,
                    "toplam": noon if hour == 12 else 0,
                }
                for hour in range(24)
            ]
            response = httpx.Response(
                200, json={"items": items, "page": {**body["page"], "total": 24}}
            )
        else:
            response = self.catalogue.respond(request)
        self.calls.append(
            (
                self.owner,
                endpoint,
                json.dumps(body, sort_keys=True),
                now,
                retry,
                response.status_code,
            )
        )
        return response


def purge_plan_owner(plant: Plant) -> None:
    from pyracast import trash

    tenant = plant.region.tenant_id
    member = Membership.objects.get(tenant_id=tenant, role=WorkspaceRole.ADMIN).user
    trash_region(Member(member), tenant, plant.region_id)
    expired = timezone.now() + timedelta(days=31)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(trash, "PURGE_CHUNK_SIZE", 1)
        patch.setattr(trash, "PURGE_STATEMENT_BUDGET", 2)
        assert trash.purge_expired(expired)["plants"] == 0
    assert trash.purge_expired(expired)["plants"] == 1
    assert not Plant.objects.filter(pk=plant.pk).exists()


def _plan_history(
    plant: Plant, operator: User, market: Market, code: str, unit: tuple[int, str]
) -> None:
    from pyracast.epias import EpiasError, kgup_day_bounds
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job
    from pyracast.metering.official_schedules import (
        OfficialScheduleUnitInput,
        collect_official_schedule,
        configure_official_schedule,
        confirm_official_schedule_basis,
        discover_official_schedule_mapping,
        official_schedule_hours,
        revoke_official_schedule,
    )
    from pyracast.plants.models import MeasurementBasis

    transport = market.plan_market
    assert transport is not None
    transport.owner = plant.pk
    conn = EpiasConnection.objects.get(plant=plant)
    now = market.clock.now
    day = MORNING.date() + timedelta(days=1)
    bounds = kgup_day_bounds(day)
    auto = discover_official_schedule_mapping(conn.pk, conn.revision, now=now)
    assert auto is not None
    confirm_official_schedule_basis(
        auto.pk, actor=operator, starts_on=None, measurement_basis=MeasurementBasis.NET_EXPORT
    )
    job = OfficialScheduleJob.objects.create(
        mapping=auto,
        target_date=day,
        available_at=now,
        retry_until=datetime.combine(day + timedelta(days=1), time(9), TIMEZONE),
    )
    assert run_official_schedule_job(job.pk, now=now)
    original = official_schedule_hours(plant, *bounds, known_by=now)
    assert len(original) == 24
    market.clock.advance(timedelta(minutes=1))
    assert revoke_official_schedule(auto.pk, actor=operator)
    assert discover_official_schedule_mapping(conn.pk, conn.revision, now=market.clock.now) is None
    assert official_schedule_hours(plant, *bounds) == []
    entry = transport.catalogue.catalogue[code]

    def manual() -> OfficialScheduleMapping:
        return configure_official_schedule(
            plant.pk,
            actor=operator,
            starts_on=day,
            ends_before=None,
            units=[OfficialScheduleUnitInput(entry.units[0][0], *unit)],
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )

    override = manual()
    assert collect_official_schedule(override.pk, day)
    transport.catalogue.plant_units(
        code, (entry.units[0][0], 842, "40W000000000842Z"), pms_id=entry.pms_id
    )
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
        collect_official_schedule(override.pk, day + timedelta(days=1), refresh=True)
    assert official_schedule_hours(plant, *bounds) == []
    assert revoke_official_schedule(override.pk, actor=operator)
    transport.catalogue.catalogue[code] = entry
    assert collect_official_schedule(manual().pk, day)
    assert len(official_schedule_hours(plant, *bounds)) == 24
    assert official_schedule_hours(plant, *bounds, known_by=now) == original


def exercise_plan_decisions(
    a: Applicant, operator: User, market: Market, order: str, *, purge: bool
) -> dict[str, Any]:
    from pyracast.orchestration.delivery_health import (
        CHECKS,
        DISPATCH_LAG,
        Window,
        delivery_health,
        listed,
    )
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.platform_admin.plant_list import PLANT_SCOPES
    from tests.support.plan_link import OTHER_UNIT, UNIT

    catalogue = MarketServer(catalogue={})
    catalogue.plant_units(CODE, (502, *UNIT), pms_id=71)
    catalogue.plant_units(OTHER_CODE, (503, *OTHER_UNIT), pms_id=82)
    transport = PlanMarket(catalogue, a.plant.pk)
    market.plan_market = transport
    clock = market.clock

    def denied(caller: Applicant, target: Plant | None) -> None:
        plant_id = target.pk if target else caller.plant.pk + 1
        region_id = target.region_id if target else caller.plant.region_id + 1
        url = caller.url.rsplit("plants/", 1)[0] + f"plants/{plant_id}/performance/"
        assert caller.client.get(url).status_code == 404
        denied_page = caller.client.get(
            reverse("admin:workspace_official_schedules", args=(region_id,))
        )
        assert denied_page.status_code == 302
        assert denied_page["Location"].startswith("/admin/login/")

    def neighbor(position: str) -> None:
        if order != position:
            clock.advance(timedelta(minutes=1))
            denied(a, None)
            return
        b = applicant("South", OTHER_CODE, FIRST_DAY)
        proposal = PlantCodeProposal.objects.open().get(plant=b.plant)
        reconcile_directory_at(clock.now)
        b.confirm()
        b.approve(operator)
        assert reconcile_production() == [proposal.pk]
        EpiasCollectionJob.objects.filter(plant=b.plant).delete()
        MeterRequirement.objects.filter(
            period__collection__metersubscription__plant=b.plant
        ).delete()
        ScheduleDiscoveryJob.objects.filter(connection_revision__connection__plant=b.plant).delete()
        b.plant.refresh_from_db()
        _plan_history(b.plant, operator, market, OTHER_CODE, OTHER_UNIT)
        denied(a, b.plant)
        denied(b, a.plant)
        b.bin()
        b.restore()
        if purge:
            purge_plan_owner(b.plant)
            assert not ScheduleReceipt.objects.filter(mapping__plant_id=b.plant.pk).exists()
            assert OTHER_UNIT[1] not in json.dumps(
                list(ScheduleReceipt.objects.values_list("unit_evidence", flat=True))
            )

    neighbor("first")
    _plan_history(a.plant, operator, market, CODE, UNIT)
    neighbor("last")
    health = delivery_health(clock.now)
    shared = {"power-plant-list-by-organization-id", "organization-list", "uevcb-list-bulk"}
    assert sum(call[1] == "organization-list" for call in transport.calls) == 2
    assert sum(call[1] == "uevcb-list-bulk" for call in transport.calls) == 2
    calls = [
        call[1:] for call in transport.calls if call[0] == a.plant.pk and call[1] not in shared
    ]
    assert sum(call[0] == "dpp-first-version" for call in calls) == 1
    return {
        "calls": calls,
        "alarms": tuple(
            item.key
            for item in CHECKS
            if item.scope in PLANT_SCOPES
            and item.key in health.alarms
            and listed(item, Window(clock.now, DISPATCH_LAG)).filter(pk=a.plant.region_id).exists()
        ),
    }
