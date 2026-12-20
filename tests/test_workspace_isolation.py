import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
import pytest
from allauth.usersessions.models import UserSession
from django.conf import LazySettings, settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import caches
from django.core.handlers.wsgi import WSGIRequest
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.http import QueryDict
from django.test import Client
from django.urls import get_resolver, reverse
from django.urls.resolvers import RoutePattern
from django.utils import timezone
from django.utils.functional import cached_property
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker
from openpyxl import load_workbook
from rest_framework import serializers
from rest_framework.parsers import JSONParser

from pyracast.accounts import support
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import (
    Membership,
    SupportClosing,
    SupportRead,
    UserLanguagePreference,
    WorkspaceInvitation,
)
from pyracast.api.permissions import ROUTE_POLICIES, TENANT, Access, Policy, resource_of
from pyracast.epias import TIMEZONE, EpiasClient
from pyracast.irradiance import local_day_bounds
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.directory_models import DirectoryNameNotice, DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MeterEdition,
    MeterReceipt,
    MeterSend,
    MeterWithdrawal,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
    PlantCodeProposal,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import enqueue_official_schedule_jobs
from pyracast.metering.official_schedules import production_plant_code
from pyracast.metering.operations import connect_epias, reconnect_epias
from pyracast.metering.periods import withdraw_meter_edition
from pyracast.notifications.mail import message_id
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.delivery_health import (
    CHECKS,
    DISPATCH_LAG,
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.orchestration.dispatcher import dispatch_epias
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.waiting_steps import CHECK_KEY, WaitingStep, waiting_steps
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Values as CapacityValues
from pyracast.plants.comparison_workbook import XLSX_MIME
from pyracast.plants.measurements import meter_hours_by_source
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    Plant,
    PlantRegimeEvidence,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import read_models
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.domain import NOW, System, make_system
from tests.support.epias import PASSWORD, USERNAME
from tests.support.meter_periods import CODE, OTHER_CODE, Meter, attach, release
from tests.support.metering import run_admitted_epias_job
from tests.support.metering_settlement import SettlementClient, month_data
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import recorded_access
from tests.support.notifications import LOCAL_MAIL
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.openapi import components, document
from tests.support.plant_operations import make_plant
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition
from tests.support.route_requests import concrete, walk_routes
from tests.support.series_reads import HOUR, SeriesReads, company_plan, local_day, plan_day_start
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import (
    editing_on,
    operator_in_visit,
    support_headers,
    switch_editing,
)
from tests.support.weather_accounts import seed_services
from tests.support.weather_loads import Clock, WeatherScenario
from tests.support.weather_loads import weather as weather
from tests.support.workspace_isolation import (
    ACTORS,
    CASES,
    CONNECTION_TIME,
    FIRST_DAY,
    LIVE_METER_DAYS,
    MORNING,
    NOT_REFERENCES,
    RETRY_TIME,
    SUPPORT_CHANGES,
    SUPPORT_READS,
    Actor,
    Applicant,
    Attempt,
    Call,
    Comparison,
    Form,
    Market,
    Outcome,
    RowChanges,
    Values,
    WorkspacePair,
    applicant,
    build_pair,
    check_settled_view,
    comparison_for,
    control_run,
    copied_history,
    database_fingerprint,
    decode_baseline,
    directory_digests,
    drain,
    encode_baseline,
    enroll_at_covered_point,
    held_weather,
    meter_horizon_sampled,
    observation_digests,
    point_evidence,
    reconcile_directory_at,
    record_plan_receipt,
    row_changes,
    rows_as_json,
    sample_cold_entry,
    sample_meter_horizon,
    seed_older_weather_history,
    session_rows,
    shared_baseline,
    start_weather,
    weather_attempts,
)
from tests.support.workspace_screens import client_for

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

pytestmark = pytest.mark.django_db(transaction=True)

type Answer = tuple[int, object]
TENANT_SLOT = "path:tenant_id"
FOREIGN_WORKSPACE: Mapping[Actor, Outcome] = {
    "administrator": Outcome(403, "membership_required"),
    "viewer": Outcome(403, "membership_required"),
    "visit": Outcome(403, "support_ended"),
}


@dataclass(frozen=True)
class Sent:
    answer: Answer
    changes: RowChanges
    reads: frozenset[str]


def _workbook(response: _MonkeyPatchedWSGIResponse) -> object:
    sheets = load_workbook(BytesIO(response.content), read_only=True)
    return {
        "type": response["Content-Type"],
        "file": response["Content-Disposition"],
        "sheets": [list(sheet.iter_rows(values_only=True)) for sheet in sheets.worksheets],
    }


def _answer(response: _MonkeyPatchedWSGIResponse) -> Answer:
    if response.get("Content-Type", "").startswith(XLSX_MIME):
        return response.status_code, _workbook(response)
    if response.get("Content-Type", "").startswith("text/csv"):
        return response.status_code, b"".join(response).decode("utf-8-sig")
    if not response.content:
        return response.status_code, None
    return response.status_code, response.json()


def _names_an_id(key: str) -> bool:
    return key in ("id", "ids", "memberships", "role_members") or key.endswith(("_id", "_ids"))


def _id_values(node: object, key: str = "") -> Iterator[int]:
    if isinstance(node, dict):
        for name, value in node.items():
            yield from _id_values(value, name)
    elif isinstance(node, list):
        for item in node:
            yield from _id_values(item, key)
    elif isinstance(node, int) and not isinstance(node, bool) and _names_an_id(key):
        yield node


def _assert_nothing_of_a(pair: WorkspacePair, body: object, where: object) -> None:
    assert pair.a.canary not in json.dumps(body, default=str), where
    assert [value for value in _id_values(body) if value in pair.a_ids] == [], where


def _assert_no_row_of_a(pair: WorkspacePair, changes: RowChanges, where: object) -> None:
    assert not (changes.changed | changes.removed) & pair.a_rows, where
    for row in rows_as_json(changes.added | changes.changed):
        assert [value for value in _id_values(row) if value in pair.a_ids] == [], (where, row)


def _session_key(client: Client) -> str | None:
    cookie = client.cookies.get(settings.SESSION_COOKIE_NAME)
    return None if cookie is None else cookie.value


def _carried(call: Call, slot: str, value: int) -> bool:
    place, _, name = slot.partition(":")
    if place == "path":
        return True
    if place == "query":
        return call.query.get(name) == str(value)
    return value in _at(call.body, name.removeprefix("/").split("/"))


def _at(node: object, parts: list[str]) -> Iterator[object]:
    if not parts:
        yield node
    elif parts[0] == "*" and isinstance(node, list):
        for item in node:
            yield from _at(item, parts[1:])
    elif isinstance(node, dict) and parts[0] in node:
        yield from _at(node[parts[0]], parts[1:])


class InputReads:
    """Every request input a view reads, by slot pointer, while recording: the keys it looks up
    and the fields of each serializer it builds from them."""

    def __init__(self) -> None:
        self._pointers: set[str] | None = None
        self._built: list[serializers.BaseSerializer[Any]] = []

    def read(self, pointer: str) -> None:
        if self._pointers is not None:
            self._pointers.add(pointer)

    def built(self, serializer: serializers.BaseSerializer[Any]) -> None:
        if self._pointers is not None:
            self._built.append(serializer)

    @contextmanager
    def recording(self) -> Iterator[set[str]]:
        pointers: set[str] = set()
        self._pointers, self._built = pointers, []
        try:
            yield pointers
        finally:
            self._pointers = None
            pointers.update(pointer for built in self._built for pointer in _fields_read(built))


def _fields_read(serializer: serializers.BaseSerializer[Any]) -> Iterator[str]:
    if isinstance(serializer.initial_data, _ReadQuery):
        return (f"query:{pointer.removeprefix('/')}" for pointer in _field_pointers(serializer, ""))
    return (f"body:{pointer}" for pointer in _field_pointers(serializer, ""))


def _field_pointers(field: serializers.Field[Any, Any, Any, Any], at: str) -> Iterator[str]:
    if isinstance(field, serializers.ListSerializer | serializers.ListField):
        assert field.child is not None
        yield from _field_pointers(field.child, f"{at}/*")
    elif isinstance(field, serializers.Serializer):
        for name, child in field.fields.items():
            if not child.read_only:
                yield from _field_pointers(child, f"{at}/{name}")
    else:
        yield at


class _ReadMapping(dict[str, Any]):
    def __init__(self, data: Mapping[str, Any], at: str, inputs: InputReads) -> None:
        super().__init__(data)
        self._at, self._inputs = at, inputs

    def _pointer(self, key: object) -> str:
        return f"{self._at}/{key}"

    def _read(self, key: str, value: object) -> Any:
        pointer = self._pointer(key)
        self._inputs.read(pointer)
        return _read_from(value, pointer, self._inputs)

    def __getitem__(self, key: str) -> Any:
        return self._read(key, super().__getitem__(key))

    def get(self, key: str, default: object = None) -> Any:
        return self._read(key, super().get(key, default))

    def __contains__(self, key: object) -> bool:
        self._inputs.read(self._pointer(key))
        return super().__contains__(key)

    # Overriding iteration makes dict() and ** read each key through __getitem__.
    def __iter__(self) -> Iterator[str]:
        return super().__iter__()

    def values(self) -> Any:
        return [value for _key, value in self.items()]

    def items(self) -> Any:
        return [(key, self._read(key, value)) for key, value in super().items()]

    def copy(self) -> Any:
        return type(self)(dict(self.items()), self._at, self._inputs)


class _ReadQueryValues(_ReadMapping):
    def _pointer(self, key: object) -> str:
        return f"{self._at}{key}"


class _ReadItems(list[Any]):
    def __init__(self, items: list[Any], at: str, inputs: InputReads) -> None:
        super().__init__(items)
        self._at, self._inputs = f"{at}/*", inputs

    def __iter__(self) -> Iterator[Any]:
        self._inputs.read(self._at)
        return (_read_from(item, self._at, self._inputs) for item in super().__iter__())

    def __getitem__(self, index: Any) -> Any:
        self._inputs.read(self._at)
        item = super().__getitem__(index)
        if isinstance(index, slice):
            return _ReadItems(item, self._at.removesuffix("/*"), self._inputs)
        return _read_from(item, self._at, self._inputs)


def _read_from(value: object, at: str, inputs: InputReads) -> Any:
    if isinstance(value, dict):
        return _ReadMapping(value, at, inputs)
    if isinstance(value, list):
        return _ReadItems(value, at, inputs)
    return value


class _ReadQuery(QueryDict):
    inputs = InputReads()

    def __getitem__(self, key: str) -> Any:
        self.inputs.read(f"query:{key}")
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self.inputs.read(f"query:{key}")
        return super().get(key, default)

    def getlist(self, key: str, default: Any = None) -> Any:
        self.inputs.read(f"query:{key}")
        return super().getlist(key, default)

    def __contains__(self, key: object) -> bool:
        self.inputs.read(f"query:{key}")
        return super().__contains__(key)

    def dict(self) -> Any:
        return _ReadQueryValues(super().dict(), "query:", self.inputs)


def _query_read_through(request: WSGIRequest) -> QueryDict:
    return _ReadQuery(request.META.get("QUERY_STRING", ""), encoding=request.encoding)


@pytest.fixture
def inputs(monkeypatch: pytest.MonkeyPatch) -> InputReads:
    recorder = InputReads()
    parse = JSONParser.parse
    construct = serializers.BaseSerializer.__init__

    def parsed(parser: JSONParser, *args: Any, **kwargs: Any) -> Any:
        return _read_from(parse(parser, *args, **kwargs), "body:", recorder)

    def constructed(serializer: serializers.BaseSerializer[Any], *args: Any, **kwargs: Any) -> None:
        construct(serializer, *args, **kwargs)
        if "data" in kwargs:
            recorder.built(serializer)

    query = cached_property(_query_read_through)
    query.__set_name__(WSGIRequest, "GET")
    monkeypatch.setattr(JSONParser, "parse", parsed)
    monkeypatch.setattr(serializers.BaseSerializer, "__init__", constructed)
    monkeypatch.setattr(_ReadQuery, "inputs", recorder)
    monkeypatch.setattr(WSGIRequest, "GET", query)
    return recorder


# DRF's content negotiation looks for its format override in every request's query.
FRAMEWORK_READS = frozenset({"query:format"})


def _undeclared(reads: frozenset[str], declared: set[str]) -> set[str]:
    return {
        pointer
        for pointer in reads - FRAMEWORK_READS
        if pointer not in declared and not any(d.startswith(pointer + "/") for d in declared)
    }


@dataclass(frozen=True)
class Exchange:
    pair: WorkspacePair
    route: str
    method: str
    inputs: InputReads

    def send(self, actor: Actor, form: Form, values: Values) -> Sent:
        call = form.build(self.pair, values)
        missing = [slot for slot, value in values.items() if not _carried(call, slot, value)]
        assert missing == [], (self.route, self.method, form.name, missing)
        client = self.pair.clients[actor]
        caches["throttle"].clear()
        session = _session_key(client)
        before = database_fingerprint()
        with self.inputs.recording() as reads:
            response = client.generic(
                self.method,
                self._path(call, values),
                call.body
                if isinstance(call.body, bytes)
                else b""
                if call.body is None
                else json.dumps(call.body).encode(),
                content_type=call.content_type,
                headers=self.pair.headers(actor),
            )
        answer = _answer(response)
        where = (self.route, self.method, form.name, actor)
        changes = _without_the_callers_session(
            row_changes(before, database_fingerprint()), session, _session_key(client)
        )
        support_changes = changes.of(SUPPORT_CHANGES)
        assert not support_changes, (where, rows_as_json(support_changes.added))
        changes = self._without_the_visits_read(actor, answer[0], values, changes, where)
        _assert_nothing_of_a(self.pair, answer[1], where)
        return Sent(answer, changes, frozenset(reads))

    def _path(self, call: Call, values: Values) -> str:
        path = concrete(
            self.route,
            {
                name.removeprefix("path:"): value
                for name, value in values.items()
                if name.startswith("path:")
            },
        )
        return f"{path}?{urlencode(call.query)}" if call.query else path

    def _without_the_visits_read(
        self, actor: Actor, status: int, values: Values, changes: RowChanges, where: object
    ) -> RowChanges:
        """Only a visit's successful read records a support read: what it read, once."""
        reads = changes.of(SUPPORT_READS)
        if not reads:
            return changes
        succeeded = 200 <= status < 300
        assert (actor, self.method, succeeded) == ("visit", "GET", True), (
            where,
            rows_as_json(reads.added),
        )
        assert not reads.changed | reads.removed, (where, reads)
        assert len(reads.added) == 1, (where, rows_as_json(reads.added))
        expected = {
            "visit_id": self.pair.visit.pk,
            "resource": resource_of(self.route),
            "site_id": values.get("path:region_id"),
        }
        (row,) = rows_as_json(reads.added)
        assert {name: row[name] for name in expected} == expected, (where, row)
        return changes.without(reads.added)


def _without_the_callers_session(
    changes: RowChanges, before: str | None, after: str | None
) -> RowChanges:
    """A request may save its caller's session and device; it removes them only by a new key."""
    own = session_rows({key for key in (before, after) if key is not None})
    replaced = session_rows({before} - {after} if before is not None else set())
    return RowChanges(changes.added - own, changes.changed - own, changes.removed - replaced)


def _refusal(policy: Policy, actor: Actor) -> Outcome | None:
    if policy.access == Access.ADMIN and actor == "viewer":
        return Outcome(403, "workspace_admin_required")
    if policy.access == Access.PERSONAL and actor == "visit":
        return Outcome(403, "permission_denied")
    return None


def _assert_outcome(pair: WorkspacePair, sent: Sent, outcome: Outcome, where: object) -> None:
    status, body = sent.answer
    code = body.get("code") if isinstance(body, dict) and status >= 400 else None
    assert (status, code) == (outcome.status, outcome.code), (where, body)
    if outcome.shows is not None and outcome.of is not None:
        assert outcome.shows(body) == outcome.of(pair.b), (where, body)
    if outcome.changes is not None:
        assert sent.changes.changed == outcome.changes(pair.b), (where, sent.changes)
    if outcome.stored is not None and outcome.stored_as is not None:
        assert outcome.stored(pair.b) == outcome.stored_as(pair.b), where


def _values(
    pair: WorkspacePair, form: Form, foreign: frozenset[str] = frozenset(), *, absent: bool = False
) -> Values:
    """B's value in every slot, except A's (or an absent one) in the foreign slots."""
    return {
        slot: (pair.absent if absent else source(pair.a)) if slot in foreign else source(pair.b)
        for slot, source in form.slots.items()
    }


def _variants(form: Form) -> list[tuple[str, frozenset[str]]]:
    references = [slot for slot in form.slots if slot != TENANT_SLOT]
    variants = [("another workspace", frozenset(form.slots))] if form.slots else []
    variants += [(slot, frozenset({slot})) for slot in references]
    if len(references) > 1:
        variants.append(("every reference", frozenset(references)))
    return variants


def _control(policy: Policy) -> Actor:
    return "viewer" if policy.access == Access.PERSONAL else "administrator"


SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "format",
        "enum",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "nullable",
        "default",
        "description",
        "required",
    }
)
STRUCTURE = frozenset({"$ref", "allOf", "oneOf", "anyOf", "properties", "items"})
SCALARS = frozenset({"integer", "number", "string", "boolean"})


def _leaves(node: Mapping[str, Any], at: str) -> Iterator[tuple[str, Mapping[str, Any]]]:
    assert node.keys() <= SCHEMA_KEYWORDS | STRUCTURE, (
        at,
        node.keys() - SCHEMA_KEYWORDS - STRUCTURE,
    )
    if "$ref" in node:
        yield from _leaves(components()[node["$ref"].rsplit("/", 1)[1]], at)
        return
    branches = [*node.get("allOf", ()), *node.get("oneOf", ()), *node.get("anyOf", ())]
    for branch in branches:
        yield from _leaves(branch, at)
    for name, child in node.get("properties", {}).items():
        yield from _leaves(child, f"{at}/{name}")
    if "items" in node:
        yield from _leaves(node["items"], f"{at}/*")
    if not branches and node.keys().isdisjoint({"properties", "items"}):
        assert node.get("type") in SCALARS or "enum" in node, (at, node)
        yield at, node


def _schema_path(route: str) -> str:
    return "/" + re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", route)


def _operation(route: str, method: str) -> Mapping[str, Any] | None:
    operations: Mapping[str, Any] = document()["paths"].get(_schema_path(route), {})
    return operations.get(method.lower())


def operation_inputs(route: str, method: str) -> dict[str, Mapping[str, Any]]:
    """Every input the live schema declares for an operation, by slot pointer."""
    operation = _operation(route, method)
    if operation is None:
        return {}
    inputs = {
        f"{parameter['in']}:{parameter['name']}{pointer}": leaf
        for parameter in operation.get("parameters", ())
        for pointer, leaf in _leaves(parameter["schema"], "")
    }
    for content in operation.get("requestBody", {}).get("content", {}).values():
        inputs.update((f"body:{pointer}", leaf) for pointer, leaf in _leaves(content["schema"], ""))
    return inputs


def _names_a_record(leaf: Mapping[str, Any]) -> bool:
    return leaf.get("type") == "integer" or (leaf.get("type") == "string" and "enum" not in leaf)


def test_every_workspace_route_and_input_has_an_isolation_case() -> None:
    views = dict(walk_routes(get_resolver().url_patterns))
    workspace_routes = {
        route
        for route in views
        if route.startswith("api/") and "tenant_id" in RoutePattern(route).regex.groupindex
    }
    assert workspace_routes <= ROUTE_POLICIES.keys()
    assert set(CASES) == {
        (route, method) for route, methods in ROUTE_POLICIES.items() for method in methods
    }
    assert {(route, method) for route, method, _ in NOT_REFERENCES} <= CASES.keys()
    unaccounted: dict[tuple[str, str], object] = {}
    for (route, method), case in CASES.items():
        if _operation(route, method) is None:
            assert views[route].__dict__["cls"].schema is None, (route, method)
            assert not RoutePattern(route).regex.groupindex, (route, method)
        inputs = operation_inputs(route, method)
        slots = {slot for form in case.forms for slot in form.slots}
        noted = {pointer for (r, m, pointer) in NOT_REFERENCES if (r, m) == (route, method)}
        references = {pointer for pointer, leaf in inputs.items() if _names_a_record(leaf)}
        if slots & noted or references != slots | noted:
            unaccounted[route, method] = {
                "unclassified": sorted(references - slots - noted),
                "not inputs that name a record": sorted((slots | noted) - references),
                "both a slot and noted": sorted(slots & noted),
            }
    assert unaccounted == {}, json.dumps(
        {" ".join(key): value for key, value in unaccounted.items()}, indent=1
    )


@pytest.fixture
def pair(monkeypatch: pytest.MonkeyPatch) -> WorkspacePair:
    return build_pair(monkeypatch)


def test_market_organization_numbers_exceed_workspace_record_ids(pair: WorkspacePair) -> None:
    (form,) = CASES[TENANT + "market-participant/", "PUT"].forms
    update = form.build(pair, _values(pair, form))
    for number in (
        pair.a.participant.organization_id,
        pair.b.participant.organization_id,
        int(update.body["organization_id"]),
    ):
        assert number is not None
        assert number > pair.absent


def _another_workspace_is_absent(exchange: Exchange, form: Form, actor: Actor) -> dict[str, Sent]:
    """Every variant answers as if A's references named nothing; returns the absent answers."""
    pair, route, method = exchange.pair, exchange.route, exchange.method
    policy = ROUTE_POLICIES[route][method]
    absent_answers: dict[str, Sent] = {}
    for variant, foreign in _variants(form):
        where = (route, method, form.name, actor, variant)
        outcome = (
            FOREIGN_WORKSPACE[actor]
            if TENANT_SLOT in foreign
            else _refusal(policy, actor) or form.refused(foreign)[actor]
        )
        of_a = exchange.send(actor, form, _values(pair, form, foreign))
        absent = exchange.send(actor, form, _values(pair, form, foreign, absent=True))
        assert of_a.answer == absent.answer, where
        _assert_outcome(pair, absent, outcome, where)
        for sent in (of_a, absent):
            assert not sent.changes, (
                where,
                rows_as_json(sent.changes.added | sent.changes.changed),
            )
        absent_answers[variant] = absent
    return absent_answers


@pytest.mark.parametrize(
    ("route", "method"), list(CASES), ids=[f"{method} {route}" for route, method in CASES]
)
def test_a_member_of_another_workspace_cannot_tell_or_touch_its_objects(
    route: str, method: str, pair: WorkspacePair, inputs: InputReads
) -> None:
    case = CASES[route, method]
    policy = ROUTE_POLICIES[route][method]
    control = _control(policy)
    exchange = Exchange(pair, route, method, inputs)
    absent_answers = {
        (form.name, actor): _another_workspace_is_absent(exchange, form, actor)
        for form in case.forms
        for actor in ACTORS
    }
    declared = set(operation_inputs(route, method))
    reads = method == "GET" or not any(form.slots for form in case.forms)
    for form in case.forms:
        for actor in ACTORS if reads else (control,):
            where = (route, method, form.name, actor, "positive")
            positive = exchange.send(actor, form, _values(pair, form))
            _assert_outcome(pair, positive, _refusal(policy, actor) or form.positive[actor], where)
            _assert_no_row_of_a(pair, positive.changes, where)
            if method == "GET":
                assert not positive.changes, (where, rows_as_json(positive.changes.added))
            if actor != control:
                continue
            assert _undeclared(positive.reads, declared) == set(), where
            for slot in form.slots.keys() - {TENANT_SLOT}:
                absent = absent_answers[form.name, actor][slot]
                assert absent.answer != positive.answer or positive.changes, (where, slot)


def test_a_member_of_another_workspace_alone_is_invited_as_a_new_address(
    pair: WorkspacePair,
) -> None:
    email = pair.a.screens.viewer.email
    response = pair.clients["administrator"].post(
        f"/api/tenants/{pair.b.tenant_id}/invitations/",
        {"email": email},
        content_type="application/json",
    )
    assert response.status_code == 201, response.json()
    assert WorkspaceInvitation.objects.filter(tenant_id=pair.b.tenant_id, email=email).exists()


def test_layout_routes_enforce_tenant_and_role_boundaries(pair: WorkspacePair) -> None:
    from django.urls import reverse

    plant_a_url = (
        f"/api/tenants/{pair.a.tenant_id}/regions/{pair.a.region_id}/plants/{pair.a.plant.pk}/"
    )
    plant_b_url = (
        f"/api/tenants/{pair.b.tenant_id}/regions/{pair.b.region_id}/plants/{pair.b.plant.pk}/"
    )
    layout_a_url = reverse("admin:workspace_plant_layout", args=(pair.a.region_id, 1))

    # Cross-tenant admin and viewer cannot read or mutate workspace A's plant or console layout.
    for role in ("administrator", "viewer"):
        client = pair.clients[role]
        plants = client.get(f"/api/tenants/{pair.a.tenant_id}/regions/{pair.a.region_id}/plants/")
        assert plants.status_code == 403
        edit = client.put(
            plant_a_url,
            {
                "name": "Hijack",
                "production_start": "2025-10-23",
                "measurement_basis": "net_export",
                "expected_revision": 1,
            },
            content_type="application/json",
        )
        assert edit.status_code == 403
        correction = client.post(
            f"{plant_a_url}capacity/",
            {
                "operation": "correct",
                "revision": 1,
                "entry": 1,
                "first_day": "2025-10-23",
                "dc_capacity_mw": 10.0,
                "export_limit_mw": 8.0,
                "inverter_station_count": None,
            },
            content_type="application/json",
        )
        assert correction.status_code == 403
        layout = client.get(layout_a_url)
        assert layout.status_code in (302, 403)
        submission = client.post(layout_a_url, {})
        assert submission.status_code in (302, 403)

    # Same-tenant viewer reads layout via GET /plants/, gets 403 on writes.
    viewer_b = pair.clients["viewer"]
    listed = viewer_b.get(f"/api/tenants/{pair.b.tenant_id}/regions/{pair.b.region_id}/plants/")
    assert listed.status_code == 200
    assert "arrays" in listed.json()["results"][0]["capacity"]["rows"][0]
    edit = viewer_b.put(
        plant_b_url,
        {
            "name": "Viewer edit",
            "production_start": "2025-10-23",
            "measurement_basis": "net_export",
            "expected_revision": 1,
        },
        content_type="application/json",
    )
    assert edit.status_code == 403
    correction = viewer_b.post(
        f"{plant_b_url}capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": "2025-10-23",
            "dc_capacity_mw": 10.0,
            "export_limit_mw": 8.0,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert correction.status_code == 403

    # Same-tenant workspace admin gets 403/redirect on console layout route.
    admin_b = pair.clients["administrator"]
    layout_b_url = reverse("admin:workspace_plant_layout", args=(pair.b.region_id, 1))
    layout = admin_b.get(layout_b_url)
    assert layout.status_code in (302, 403)
    submission = admin_b.post(layout_b_url, {})
    assert submission.status_code in (302, 403)


def _creation_step(index: int) -> None:
    assert connection.get_autocommit()
    assert not connection.in_atomic_block
    base = 100_000 + index * 10_000
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT sequencename, coalesce(last_value, 0) FROM pg_sequences "
            "WHERE schemaname = 'public' AND sequencename NOT IN "
            "('django_migrations_id_seq', 'django_content_type_id_seq', 'auth_permission_id_seq')"
        )
        for sequence, value in cursor.fetchall():
            assert value < base, (sequence, value, base)
            cursor.execute("SELECT setval(%s::regclass, %s, false)", [sequence, base])


PENDING_HISTORIES = {
    "earlier": ("b", "a"),
    "later": ("a", "b"),
    "former": ("former", "a", "purge"),
}


def _directory_ticks(moment: datetime) -> None:
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(6):
        if not dispatch_epias(actors, now=moment):
            return
        queue = broker.queues["epias"]
        message = Message.decode(queue.get_nowait())
        actors[message.actor_name](*message.args)
        queue.task_done()
    pytest.fail("Directory work did not drain")


def _pending_confirmation(
    monkeypatch: pytest.MonkeyPatch, history: tuple[str, ...], *, alone: bool
) -> list[Answer]:
    call_command("flush", verbosity=0, interactive=False)
    seed_services()
    answers: list[Answer] = []
    provider = SettlementClient()
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    start = NOW.date() - timedelta(days=90)
    for index, step in enumerate(history):
        moment = NOW + timedelta(minutes=index)
        monkeypatch.setattr(timezone, "now", lambda at=moment: at)
        if step == "a" or not alone:
            if step == "purge":
                purged = purge_expired(moment + timedelta(days=31))
                assert purged["plants"] == 1
            else:
                _creation_step(index)
                system = make_system(label=step, approved=step == "former")
                plant = create_plant(
                    Member(system.member),
                    system.tenant.pk,
                    system.region.pk,
                    PlantParameters(production_start=start, name=step.upper()),
                    CapacityValues(100, 130, start),
                )
                if step == "former":
                    attach(monkeypatch, plant, system.admin, moment)
                    release(monkeypatch, plant, system.admin, moment)
                    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
                else:
                    client = Client()
                    client.force_login(system.member)
                    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
                    url = f"{base}/plants/{plant.pk}/code/"
                    initial = client.get(url).json()
                    response = client.post(
                        url,
                        {
                            "operation": "propose",
                            "code": CODE,
                            "expected_version": initial["version"],
                        },
                        content_type="application/json",
                    )
                    assert response.status_code == 200
                    if step == "a":
                        admin, path, stale = client, url, initial["version"]
                        answers.append(_answer(response))
        _directory_ticks(moment)
        if "a" in history[: index + 1]:
            answers.append(_answer(admin.get(path)))
    state = admin.get(path).json()
    for version in (stale, state["version"]):
        response = admin.post(
            path,
            {
                "operation": "connect",
                "proposal_id": state["proposal"]["id"],
                "expected_version": version,
            },
            content_type="application/json",
        )
        answers.append(_answer(response))
    return answers


@pytest.mark.parametrize("history", PENDING_HISTORIES)
def test_pending_code_responses_are_independent_of_another_workspace(
    monkeypatch: pytest.MonkeyPatch, history: str
) -> None:
    script = PENDING_HISTORIES[history]
    alone = _pending_confirmation(monkeypatch, script, alone=True)
    together = _pending_confirmation(monkeypatch, script, alone=False)
    assert together == alone
    assert [status for status, _ in alone[-2:]] == [409, 200]


def _archive_plan(plant: Plant, day: date, retrieved: datetime, amount: int) -> None:
    start, _ = local_day_bounds(day, TIMEZONE.key)
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=day,
        ends_before=day + timedelta(days=1),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=29, uevcb_eic="40W0123456789ABC"
    )
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=mapping, target_date=day, retrieved_at=retrieved, content_sha256=f"{amount:064x}"
    )
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot,
            interval_start=start + index * HOUR,
            planned_mwh=Decimal(amount if index == 12 else 0),
        )
        for index in range(24)
    )
    record_plan_receipt(snapshot)


def _assert_market_readings(body: bytes) -> None:
    originals = [
        original
        for interval in json.loads(body)["intervals"]
        for original in interval["provider_originals"]
    ]
    assert originals
    for original in originals:
        assert set(original) == {
            "starts_at",
            "ends_at",
            "source_kind",
            "energy_mwh",
            "quality",
            "provisional",
        }


def _assert_plan_day(body: bytes, amount: int) -> None:
    [day] = json.loads(body)["days"]
    plan = day["plan_comparison"]
    assert plan["source"] == "first_kgup"
    assert plan["planned_energy_mwh"] == amount
    assert {"retrieved_at", "source_version"}.isdisjoint(plan)


@pytest.mark.parametrize(
    "route",
    [
        "production",
        "performance",
        "performance/export",
        "production/changes/preview",
        "production/changes",
    ],
)
def test_market_results_require_current_workspace_authority(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    read = series_reads
    system, plant = read.system, read.plant
    config = plant.current_configuration
    assert config is not None
    acquisition((config, provider(system, plant)), day=local_day(-1))
    _archive_plan(plant, local_day(-1), NOW - HOUR, 12)
    company_plan(read, -1, {12: 14}, priced=True)
    start = plan_day_start(read, -1)
    read.issue(-1, issued_at=start - 13 * HOUR, power_mw=9)
    other, foreign = make_plant(monkeypatch, label="second")
    other_meter = EpiasConnection.objects.create(
        plant=foreign, provider_plant_id=2, eic=OTHER_CODE, name="Second", connected_by=other.member
    )
    from tests.support.meter_periods import seed_activation

    seed_activation(other_meter)
    acquisition((foreign.current_configuration, other_meter), day=local_day(-1), values=["7"] * 24)
    _archive_plan(foreign, local_day(-1), NOW - timedelta(minutes=11), 22)
    viewer = User.objects.create_user("viewer")
    membership = Membership.objects.create(tenant=system.tenant, user=viewer)
    Membership.objects.create(tenant=other.tenant, user=system.member)
    member = client_for(viewer)
    operator, visit = operator_in_visit(system.tenant)
    headers = support_headers(operator, visit)
    editing_on(operator, visit)
    assert switch_editing(operator, visit, False).status_code == 200
    day = local_day(-1).isoformat()
    url = read.path(route)
    write = route.startswith("production/changes")
    preview = route.endswith("preview")

    def request(
        client: Client,
        path: str = url,
        *,
        configuration: int = config.pk,
        source: str = "first_kgup",
    ) -> _MonkeyPatchedWSGIResponse:
        auth = headers if client == operator else {}
        if write:
            body = {
                "configuration_id": configuration,
                "unit": "MWh",
                "changes": [
                    {
                        "action": "set",
                        "starts_at": start.isoformat(),
                        "ends_at": (start + HOUR).isoformat(),
                        "energy": 2,
                        "expected_revision_id": None,
                    }
                ],
            }
            return client.post(path, body, content_type="application/json", headers=auth)
        query = {"start_date": day, "end_date": day}
        if route.startswith("performance"):
            query.update(plan_source=source, plan_mode="live")
        return client.get(path, query, headers=auth)

    def refused(client: Client, code: str) -> None:
        response = request(client)
        assert (response.status_code, response.json()["code"]) == (403, code)

    mixed = url.replace(f"/plants/{plant.pk}/", f"/plants/{foreign.pk}/")
    absent = url.replace(f"/plants/{plant.pk}/", "/plants/999999999/")
    for client in (read.client, member):
        foreign_answer = request(client, mixed)
        assert foreign_answer.status_code == (
            403 if write and not preview and client == member else 404
        )
        assert _answer(foreign_answer) == _answer(request(client, absent))
    if write:
        invalid = request(read.client, configuration=foreign.current_configuration.pk)
        assert invalid.status_code == 404
        assert _answer(invalid) == _answer(request(read.client, configuration=999999999))
        refused(operator, "support_read_only")
        if preview:
            assert request(member).status_code == 200
        else:
            refused(member, "workspace_admin_required")
    else:
        for client in (read.client, member, operator):
            response = request(client)
            assert response.status_code == 200
            if route == "production":
                _assert_market_readings(response.content)
            else:
                company = request(client, source="company")
                assert company.status_code == 200
                if route == "performance":
                    _assert_plan_day(response.content, 12)
                    assert (company.json()["plan_comparison"]["financial_scenario"] is None) == (
                        client == member
                    )
                else:
                    assert load_workbook(BytesIO(response.content)).worksheets[2].max_column == 7
                    assert load_workbook(BytesIO(company.content)).worksheets[2].max_column == (
                        7 if client == member else 9
                    )
        assert SupportRead.objects.filter(visit=visit, site_id=plant.region_id).exists()
        second = (
            f"/api/tenants/{other.tenant.pk}/regions/{other.region.pk}/plants/{foreign.pk}/{route}/"
        )
        authorized = request(read.client, second)
        assert authorized.status_code == 200
        if route == "production":
            assert authorized.json()["intervals"][0]["provider_originals"][0]["energy_mwh"] == 7
        elif route == "performance":
            _assert_plan_day(authorized.content, 22)
        else:
            assert load_workbook(BytesIO(authorized.content)).worksheets[2]["B14"].value == 22
    membership.delete()
    refused(member, "membership_required")
    refused(client_for(other.member), "membership_required")
    support.close(visit, SupportClosing.LEFT)
    refused(operator, "support_ended")
    assert not ProductionObservation.objects.filter(plant__in=[plant, foreign]).exists()
    if write:
        assert request(read.client).status_code == 200
        assert ProductionObservation.objects.filter(plant=plant).count() == int(not preview)


def _neighbor_action(index: int, b: Applicant, operator: User) -> None:
    if index == 7:
        PlantRegimeEvidence.objects.create(
            plant=b.plant,
            kind="epdk_licence",
            reference="South",
            checked_by=operator,
            checked_at=timezone.now(),
        )
        b.approve(operator)
    elif index == 8:
        _archive_plan(
            b.plant, MORNING.date() - timedelta(days=1), timezone.now() - timedelta(minutes=13), 22
        )
        b.correct()
        b.report_outage()
        b.schedule()
    elif index == 9:
        suspended = decide_review(operator, b.plant.region_id, "suspend", reason="Check readings")
        assert suspended
    elif index == 10:
        b.approve(operator)
    elif index in (11, 13, 76):
        b.bin()
    elif index in (12, 14):
        b.restore()
    elif index == 77:
        purged = purge_expired(timezone.now() + timedelta(days=31))
        assert purged == {"plants": 1, "regions": 1}


def _review(a: Applicant, admin: Client, operator: User) -> dict[str, Any]:
    region = a.plant.region_id
    now = timezone.now()
    waiting = waiting_steps(now).get(region, ())
    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting
    regions = list(listed(check(CHECK_KEY), Window(now, DISPATCH_LAG)).values_list("pk", flat=True))
    health = delivery_health(now)
    assert len(regions) == health.counts.get(CHECK_KEY, 0)
    alarms = tuple(
        item.key
        for item in CHECKS
        if item.scope == "plants"
        and item.key in health.alarms
        and listed(item, Window(now, DISPATCH_LAG)).filter(pk=region).exists()
    )
    proposals = PlantCodeProposal.objects.open().filter(plant=a.plant)
    attention = read_models._production_attention(proposals)
    assert not attention
    result: dict[str, Any] = {
        "alarms": alarms,
        "waiting": waiting,
        "count": regions.count(region),
        "listed": region in regions,
        "actions": read_models.waiting_step_actions(now).get(region, ()),
        "attention": attention,
    }
    for language in ("en", "tr"):
        UserLanguagePreference.objects.update_or_create(
            user=operator, defaults={"language": language}
        )
        response = admin.get(reverse("admin:workspace_plant", args=(region,)))
        assert response.status_code == 200
        html = response.content.decode()
        assert f'lang="{language}"' in html
        assert "South" not in html
        result[language] = html
    return result


OLDER_START = MORNING.date() - timedelta(days=80)


def _issued_manifest(plant: Plant, slot: datetime) -> dict[str, Any]:
    from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
    from pyracast.method_forecasts.replay_reads import output_reproduced, run_arm
    from pyracast.plants.comparison_figure import issued_hourly_forecast

    issues = MethodIssue.objects.filter(plant=plant, origin="live", slot_at=slot)
    issue = issues.filter(status="issued").order_by("target_date").first()
    assert issue is not None, list(issues.values("status", "diagnostics"))
    assert isinstance(issue.inputs, dict)
    call = recorded_call(issue)
    prepared = call.prepare()
    assert recorded_inputs_match(issue, prepared)
    output = run_arm(issue.version, prepared, call.site)
    assert output_reproduced(
        issue.steps, issued_hourly_forecast(issue, context="replay"), output.days[issue.target_date]
    )
    assert (
        min(hour.start for hour in prepared.inputs.meter).astimezone(TIMEZONE).date()
        == issue.facts.history_from
    )
    return issue.inputs


def _next_morning(a: Applicant, operator: User, clock: Clock, *, together: bool) -> None:
    if together:
        b, member = enroll_at_covered_point(operator, clock)
        assert b.region.approved_at != a.plant.region.approved_at
    slot = MORNING + timedelta(days=2)
    clock.advance(slot - clock.now)
    drain(clock)
    north = _issued_manifest(a.plant, slot)
    if together:
        south = _issued_manifest(b, slot)
        for key in ("history_sha256", "meter_sha256", "facts_sha256", "layout_sha256"):
            assert north[key] != south[key], key
        assert set(south["weather_ids"]) < set(north["weather_ids"])
        trash_region(Member(member), b.region.tenant_id, b.region_id)
        purged = purge_expired(clock.now + timedelta(days=31))
        assert purged == {"plants": 1, "regions": 1}


def _while_reviewing(a: Applicant, admin: Client, operator: User, clock: Clock) -> None:
    from django.core.signing import Signer

    from pyracast.accounts.models import Membership, WorkspaceRole
    from tests.support.admin_setup import form_fields

    url = reverse("admin:workspace_plant", args=(a.plant.region_id,))

    def observations() -> tuple[dict[str, str], dict[str, Any]]:
        return form_fields(admin.get(url).content, "approve"), a.client.get(a.url + "code/").json()

    before = observations()
    assert before[1]["proposal"]["state"] == "found"
    signer = Signer(salt="weather-extension-preview")
    preview = signer.unsign_object(before[0]["weather_preview_token"])
    assert preview["entry"] > 0
    after_feed = (
        before[0]
        | {"weather_preview_token": signer.sign_object(preview | {"entry": 0}, compress=True)},
        before[1],
    )
    expected = before
    for code in (CODE, OTHER_CODE):
        b = applicant("South" if code == CODE else "West", code, MORNING.date() - timedelta(days=4))
        visitor = Membership.objects.create(
            tenant=b.tenant, user=a.member, role=WorkspaceRole.VIEWER
        )
        assert a.client.get(b.url + "code/").status_code == 403
        drain(clock)
        assert b.code()["proposal"]["state"] == "found"
        assert observations() == expected
        b.approve(operator)
        # Approving the first neighbor opens the shared platform feed at this point.
        expected = after_feed
        assert observations() == expected
        assert decide_review(operator, b.plant.region_id, "suspend", reason="Check readings")
        assert observations() == expected
        PlantRegimeEvidence.objects.create(
            plant=b.plant,
            kind="epdk_licence",
            reference="Licence",
            checked_by=operator,
            checked_at=clock.now,
        )
        b.approve(operator)
        b.bin()
        assert observations() == expected
        b.restore()
        drain(clock)
        assert observations() == expected
        b.bin()
        assert purge_expired(clock.now + timedelta(days=31)) == {"plants": 1, "regions": 1}
        assert observations() == expected
        visitor.delete()
        assert observations() == expected


def _run_history(
    history: str,
    clock: Clock,
    patch: pytest.MonkeyPatch | None = None,
    publications: Market | None = None,
    *,
    archive_plan: bool = True,
) -> tuple[Applicant, User, Client, list[dict[str, Any]]]:
    from pyracast.orchestration.onboarding import reconcile_production

    reviews = []
    admin, operator = verified_admin()
    start = clock.now
    extended = history in ("established", "newcomer")
    first_day = OLDER_START if extended else FIRST_DAY
    dedicated = history.startswith("directory_")
    # Finish the replacement before issuance so both histories pin the same committed attempts.
    warm_tick = (1,) if history in ("warm", "former") else ()
    replacement = (54,) if publications is not None else ()
    for index in (0, *warm_tick, *range(2, 15), 35, *replacement, 55, 65, 75, 76, 77, 2880):
        if dedicated and index not in {0, 2, 3, 4, 5, 6, 35, 55, 65, 75, 77, 2880}:
            continue
        at = start + timedelta(minutes=index)
        assert at >= clock.now
        clock.advance(at - clock.now)
        if index == 2 and history == "connected" and publications is not None:
            b = applicant(
                "South",
                OTHER_CODE,
                MORNING.date() - timedelta(days=25),
                display_name="North",
            )
        if index in (0, 2, 3, 6):
            _creation_step(index)
        if index == 0 and (
            history in ("earlier", "former", "north-first", "south-first")
            or (history == "connected" and publications is None)
        ):
            b = applicant(
                "South",
                OTHER_CODE if history == "connected" else CODE,
                MORNING.date() - timedelta(days=4),
                display_name="North" if history == "connected" else None,
            )
        if index == 1 and history == "warm":
            from pyracast.metering.models import MeterCollection
            from pyracast.metering.requirements import seed_collection

            for kind in ("realtime_generation", "settlement_injection"):
                feed = MeterCollection.objects.create(
                    eic=CODE,
                    source_kind=kind,
                    provider_plant_id=71,
                    opened_at=clock.now,
                )
                seed_collection(feed, clock.now)
        if index == 1 and history == "former":
            b.approve(operator)
            matched = b.code()
            state = b.code(
                operation="connect",
                proposal_id=matched["proposal"]["id"],
                expected_version=matched["version"],
            )
            assert state["proposal"]["state"] == "accepted"
            reconciled = reconcile_production()
            assert reconciled == [matched["proposal"]["id"]]
            state = b.code()
            assert state["connection"]["state"] == "connected"
            b.code(operation="remove", code=CODE, expected_version=state["version"])
            _archive_plan(
                b.plant, MORNING.date() - timedelta(days=1), clock.now - timedelta(minutes=23), 22
            )
            b.bin()
        if index == 2:
            a = applicant("North", CODE, first_day)
        if index == 3:
            if history == "open":
                _while_reviewing(a, admin, operator, clock)
            if history == "later":
                b = applicant("South", CODE, MORNING.date() - timedelta(days=4))
            if history == "former":
                purged = purge_expired(clock.now + timedelta(days=31))
                assert purged["plants"] == 1
        if index == 4:
            if patch is not None:
                sample_cold_entry(patch)
            a.confirm()
            if history in ("connected", "north-first", "south-first"):
                b.confirm()
        if index == 5:
            if history in ("connected", "south-first"):
                assert b.plant.pk < a.plant.pk
                if history == "connected":
                    assert b.tenant.name == a.tenant.name
                    assert b.plant.name == a.plant.name
                b.approve(operator)
            if history == "south-first":
                assert reconcile_production()
            a.approve(operator)
            if history in ("north-first", "south-first"):
                assert reconcile_production()
            if history == "north-first":
                b.approve(operator)
                assert reconcile_production()
            a.schedule()
        if index == 6 and history == "owner":
            b = applicant("South", CODE, MORNING.date() - timedelta(days=4))
        if index >= 7 and history in ("owner", "connected", "north-first", "south-first"):
            _neighbor_action(index, b, operator)
        if index == 2880 and archive_plan:
            age = timedelta(hours=1, minutes=17)
            _archive_plan(a.plant, MORNING.date() + timedelta(days=1), clock.now - age, 12)
        if patch is not None and (index == 14 or (dedicated and index == 35)):
            seed_older_weather_history(clock.now, extended=extended)
        if publications is not None and index in (6, 8, 35, 54):
            from tests.support.workspace_isolation import collect_meter_editions

            collect_meter_editions(publications, index, a, b if history == "connected" else None)
        else:
            drain(clock)
        if index == 75 and patch is not None:
            check_settled_view()
        if index == 35:
            edition = MeterEdition.objects.get(
                product="settlement_injection",
                provider_identifier=91 if dedicated else 701 if publications is not None else 71,
                wire_start_day=FIRST_DAY.replace(day=1),
            )
            assert edition.period_complete
            assert len(edition.readings) == 744
            assert edition.receipts.filter(page_count=8, received_item_count=744).exists()
            withdrawn_hour = edition.period_start + timedelta(days=10, hours=12)
            withdraw_meter_edition(
                operator.pk,
                edition_id=edition.pk,
                expected_content_sha256=edition.content_sha256,
                starts_at=withdrawn_hour,
                ends_at=withdrawn_hour + timedelta(hours=1),
                notice_reference="Recalled hour",
                notice_sha256="d" * 64,
                reason="Provider correction",
            )
            if history in ("north-first", "south-first"):
                _assert_shared_realtime_delivery(a, b, [MORNING.date() - timedelta(days=1)])
        assert not OfficialScheduleJob.objects.exists()
        if publications is not None and index == 55:
            assert _issued_manifest(a.plant, clock.now)["meter_snapshot_ids"]
        if index >= 2:
            current = a.code()
            if index in (2, 3, 6, 77):
                reviews.append(_review(a, admin, operator))
            if index >= 5:
                assert current["connection"]["state"] == "connected", current
                if index == 5:
                    if meter_horizon_sampled():
                        edition_day = (
                            clock.now.date().replace(day=1) - timedelta(days=1)
                            if publications is not None
                            else None
                        )
                        a.enter_older_days(first_day, exclude_day=edition_day)
                    version = a.responses[0][1]["version"]
                    a.code(409, operation="remove", expected_version=version, code=CODE)
                    a.code(
                        409,
                        operation="withdraw",
                        expected_version=version,
                        proposal_id=a.responses[2][1]["proposal"]["id"],
                    )
        if index == 3 and history in ("earlier", "later"):
            proposal = b.code()
            assert proposal["proposal"]["state"] == "found"
        if index == 6 and history in ("owner", "connected", "north-first", "south-first"):
            neighbor = b.code()
            if history == "owner":
                assert neighbor["proposal"]["state"] == "found"
            else:
                assert neighbor["connection"]["state"] == "connected"
                if history in ("north-first", "south-first"):
                    from pyracast.metering.models import (
                        EpiasConnectionRevision,
                        MeterSubscription,
                    )

                    north_rev = EpiasConnectionRevision.objects.get(
                        connection__plant=a.plant, revision=1
                    ).pk
                    south_rev = EpiasConnectionRevision.objects.get(
                        connection__plant=b.plant, revision=1
                    ).pk
                    north_sub = MeterSubscription.objects.get(
                        plant=a.plant, source_kind="realtime_generation", active=True
                    ).pk
                    south_sub = MeterSubscription.objects.get(
                        plant=b.plant, source_kind="realtime_generation", active=True
                    ).pk
                    if history == "north-first":
                        assert north_rev < south_rev
                        assert north_sub < south_sub
                    else:
                        assert south_rev < north_rev
                        assert south_sub < north_sub
                    _assert_shared_realtime_delivery(
                        a,
                        b,
                        [
                            MORNING.date() - timedelta(days=offset)
                            for offset in range(2, LIVE_METER_DAYS + 1)
                        ],
                    )
    return a, operator, admin, reviews


def _assert_shared_realtime_delivery(a: Applicant, b: Applicant, days: list[date]) -> None:
    from pyracast.metering.models import MeterCollection, MeterPeriod, MeterSubscription

    feed = MeterCollection.objects.get(eic=CODE, source_kind="realtime_generation")
    assert set(
        MeterSubscription.objects.filter(collection=feed, active=True).values_list(
            "plant_id", flat=True
        )
    ) == {a.plant.pk, b.plant.pk}
    for day in days:
        period = MeterPeriod.objects.select_related("latest_receipt__edition__publication").get(
            collection=feed, period_start=day, period_end=day
        )
        receipt = MeterReceipt.objects.select_related("edition__publication").get(
            request__product="realtime_generation",
            request__provider_identifier=feed.provider_plant_id,
            request__wire_start_day=day,
            request__wire_end_day=day,
            outcome="admitted",
        )
        assert period.latest_receipt_id == receipt.pk
        assert receipt.edition is not None
        publication = receipt.edition.publication
        assert publication.receipt_id == receipt.pk
        rows = list(
            EpiasSnapshot.objects.select_related("connection", "job").filter(
                connection__plant_id__in=(a.plant.pk, b.plant.pk),
                source_kind="realtime_generation",
                target_date=day,
            )
        )
        assert len(rows) == 2
        snapshots = {row.connection.plant_id: row for row in rows}
        assert set(snapshots) == {a.plant.pk, b.plant.pk}
        north, south = snapshots[a.plant.pk], snapshots[b.plant.pk]
        assert north.pk != south.pk
        assert north.connection_id != south.connection_id
        assert north.job_id != south.job_id
        for snap in (north, south):
            assert snap.complete
            assert snap.job.receipt_id == receipt.pk
            assert snap.meter_publication_id == publication.pk


def test_twin_device_activity_follows_the_script_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(CONNECTION_TIME)
    control_run(monkeypatch, clock)
    a = applicant("North", CODE, FIRST_DAY)
    assert UserSession.objects.get(user=a.member).last_seen_at == CONNECTION_TIME

    clock.advance(timedelta(minutes=1))
    a.code()
    assert UserSession.objects.get(user=a.member).last_seen_at == clock.now


def test_twin_weather_deadlines_follow_the_script_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.background.deadlines import HTTP_BODY_SECONDS
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.fetch import fetch_run
    from pyracast.openmeteo.series import HourWindow, Model, ModelSeries
    from tests.support.hosted_weather import POINT
    from tests.support.weather_loads import weather_answer

    clock = Clock(MORNING - timedelta(minutes=10))
    control_run(monkeypatch, clock)
    run = MORNING.replace(hour=0, minute=0)

    def fetch(delay: int) -> ModelSeries:
        def respond(request: httpx.Request) -> httpx.Response:
            clock.advance(timedelta(seconds=delay))
            return weather_answer(request)

        return fetch_run(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            run,
            HourWindow(run, run + timedelta(days=3)),
            now=timezone.now,
            transport=httpx.MockTransport(respond),
        )

    with pytest.raises(OpenMeteoError, match="provider_request_failed"):
        fetch(HTTP_BODY_SECONDS + 1)
    clock.advance(MORNING - clock.now)
    answer = fetch(0)
    assert answer.requests[0].received_at == MORNING


def _directory_history(
    history: str, clock: Clock, market: Market, a: Applicant, operator: User
) -> Applicant | None:
    clock.advance(timedelta(hours=6))
    start = clock.now
    _creation_step(100)
    b = None if history == "directory_alone" else applicant("South", OTHER_CODE, FIRST_DAY)
    _creation_step(101)
    access = Platform(operator)
    assert connect_epias(
        a.plant.pk,
        access=access,
        provider_plant_id=71,
        expected_version=plant_code_state(a.plant).version,
    )
    market.renamed = True
    if history == "directory_acquiring":
        assert b
        market.during = lambda: _purge_reader(b, clock)
    before = len(market.calls)
    _directory_ticks(start)
    assert len([call for owner, call in market.calls[before:] if owner is None]) == 2
    assert DirectoryNameNotice.objects.filter(provider_plant_id=71, new_name="Renamed").count() == 1
    assert PlantCodeProposal.objects.open().get(plant=a.plant).operator_verified
    if history == "directory_published":
        assert b
        assert b.code()["proposal"]["state"] == "found"
        _purge_reader(b, clock)
    count = len(market.calls)
    assert reconnect_epias(
        a.plant.pk, access=access, expected_version=plant_code_state(a.plant).version
    )
    reconcile_market_directory(clock.now)
    assert not EicVerification.objects.filter(lookup__plant=a.plant).exists()
    assert len(market.calls) == count
    clock.advance(timedelta(minutes=1))
    _creation_step(102)
    state = a.code()
    a.code(operation="propose", code="40W0000000000014", expected_version=state["version"])
    _directory_ticks(clock.now)
    assert a.code()["proposal"]["state"] == "checking"
    assert len(market.calls) == count
    market.added = True
    clock.advance(timedelta(minutes=4))
    _directory_ticks(clock.now)
    assert a.code()["proposal"]["state"] == "found"
    assert [call.endpoint for owner, call in market.calls[count:] if owner is None] == [
        "powerplant-list"
    ]
    found = a.code()
    a.code(
        operation="withdraw", proposal_id=found["proposal"]["id"], expected_version=found["version"]
    )
    market.settlement_id = 94
    clock.advance(timedelta(hours=6))
    assert reconnect_epias(
        a.plant.pk, access=access, expected_version=plant_code_state(a.plant).version
    )
    _directory_ticks(clock.now)
    linked = EpiasConnection.objects.get(plant=a.plant)
    assert linked.settlement_plant_id == 91
    assert linked.settlement_candidates == []
    assert a.code()["proposal"]["state"] == "none"
    console = plant_code_state(a.plant)
    assert console.proposal.state == "needs_review"
    assert console.contradiction is not None
    assert [row["id"] for row in console.contradiction.candidates] == [94]
    return b if history == "directory_last" else None


def _purge_reader(reader: Applicant, clock: Clock) -> None:
    public = directory_digests()
    assert public
    reader.bin()
    assert purge_expired(clock.now + timedelta(days=31))["plants"] == 1
    assert not Plant.objects.filter(pk=reader.plant.pk).exists()
    assert not PlantCodeProposal.objects.filter(plant=reader.plant).exists()
    assert not EpiasConnection.objects.filter(plant=reader.plant).exists()
    assert directory_digests() == public


def _snapshot_twin(
    a: Applicant,
    operator: User,
    admin: Client,
    reviews: list[dict[str, Any]],
    market: Market,
    provider: EpiasClient,
    weather_calls: list[tuple[object, ...]],
    observations: dict[tuple[str, str], str],
    history: str,
    *,
    finish_review: bool,
    publications: bool = False,
    together: bool | None = None,
) -> dict[str, Any]:
    with (
        copied_history(
            market,
            provider=provider,
            applicants=(a,),
            weather_calls=weather_calls,
            clients=(admin,),
        )
        if together is False
        else nullcontext()
    ):
        pages = [page.copy() for page in reviews]
        if together is not None:
            _next_morning(a, operator, market.clock, together=together)
            pages.append(_review(a, admin, operator))
        assert {table for table, _ in observations} >= {
            "hosted_weather_weatherpurchaseattempt",
            "hosted_weather_weatheracquisitionconflict",
            "hosted_weather_weatherreceipt",
            "hosted_weather_weatherusage",
            "hosted_weather_weatherservice",
            "hosted_weather_weatherterms",
            "hosted_weather_weatherperiod",
            "hosted_weather_weatherincident",
            "hosted_weather_weathergridchange",
            "hosted_weather_weathergriddisposition",
        }
        assert sum(t == "hosted_weather_weathergridchange" for t, _ in observations) == 2
        assert sum(
            t == "hosted_weather_weathergriddisposition" for t, _ in observations
        ) == 1 + int(finish_review)
        assert observations
        after = observation_digests()
        assert {key: after[key] for key in observations} == observations
        assert {table for table, _ in after.keys() - observations.keys()} == {
            "hosted_weather_weatherfeed",
            "hosted_weather_weatherpointspend",
            "hosted_weather_weatherpointrepairallowance",
            "hosted_weather_hostedrun",
            "hosted_weather_hostedrunevidence",
            "hosted_weather_hostedrunavailability",
            "hosted_weather_hostedrunrecheck",
            "hosted_weather_weatherpurchaseattempt",
            "hosted_weather_weatherreceipt",
            "hosted_weather_weatherusage",
            "hosted_weather_morningopportunity",
            "metering_meterrequest",
            "metering_metersend",
            "metering_meterreceipt",
            "metering_meteredition",
            "metering_meterpublication",
            "metering_meterwithdrawal",
        }
        assert MeterWithdrawal.objects.count() == 1
        assert MeterSend.objects.filter(call_kind="settlement_injection").count() == sum(
            item.endpoint == "injection-quantity" for _, item in market.calls
        )
        assert (
            MeterReceipt.objects.filter(outcome="admitted").count() >= MeterEdition.objects.count()
        )
        assert EpiasSnapshot.objects.filter(
            connection__plant=a.plant,
            meter_publication__edition__product="settlement_injection",
        ).exists()
        assert {call[5] for call in weather_calls} == {"history", "morning"}
        midnight = MORNING.replace(hour=0, minute=0)
        history_runs = {call[4] for call in weather_calls if call[5] == "history"}
        assert {midnight - timedelta(days=2), midnight + timedelta(days=1)} <= history_runs
        repairs = [call[7] for call in weather_calls if call[6] == "repair"]
        assert repairs == [MORNING + timedelta(minutes=10)]
        transports = (len(market.calls), len(market.sign_ins), len(weather_calls))
        calls = list(market.calls)
        day = MORNING.date() + timedelta(days=1)
        responses = a.responses_for_day(day)
        query = {
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "plan_source": "first_kgup",
            "plan_mode": "live",
        }
        live = a.client.get(a.url + "performance/", query)
        assert live.status_code == 200
        responses["live"] = live.content
        automatic = a.client.get(a.url + "performance/", query | {"plan_mode": "automatic"})
        assert automatic.status_code == 200
        responses["automatic"] = automatic.content
        exported = a.client.get(a.url + "performance/export/", query)
        assert exported.status_code == 200
        canonical = comparison_for(a, operator)
        workbook = _comparison_workbook(a, canonical)
        assert market.calls == calls
        _assert_market_readings(responses["production/"])
        for key in ("performance/", "live", "automatic"):
            _assert_plan_day(responses[key], 12)
        report = load_workbook(BytesIO(exported.content))
        sheet = report.worksheets[2]
        assert sheet.max_column == 7
        stamp = OfficialScheduleSnapshot.objects.get(mapping__plant=a.plant).retrieved_at
        assert all(
            stamp.astimezone(TIMEZONE).replace(tzinfo=None) not in row for row in sheet.values
        )
        rows = canonical.snapshot()
        for page in pages:
            for language in ("en", "tr"):
                page[language] = canonical.text(page[language])
        result = {
            "code": a.responses.copy(),
            "calls": _attempts(a, market, history),
            "editions": [canonical.response(body) for body in market.production_responses]
            if publications
            else [],
            "weather": weather_calls.copy(),
            "responses": {
                path: body if path == "code/" else canonical.response(body)
                for path, body in responses.items()
            },
            "xlsx": workbook,
            "official": canonical.workbook(exported.content),
            "observations": observations,
            "evidence": point_evidence(),
            "mail": _forecast_message(a, canonical),
            "reviews": pages,
            "records": rows,
        }
        assert transports == (len(market.calls), len(market.sign_ins), len(weather_calls))
        return result


def _histories(
    history: str, *, finish_review: bool = False, publications: bool = False
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = (
        Market(clock, settlement_id=91)
        if history.startswith("directory_")
        else Market(clock, settlement_directory={})
        if publications
        else Market(clock)
    )
    if history in ("warm", "former"):
        market.opening = clock.now + timedelta(minutes=1)
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=httpx.MockTransport(market.respond)) as http,
    ):
        control_run(patch, clock)
        sample_meter_horizon(patch)
        seed_services()
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        patch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        weather_calls = weather_attempts(patch, clock)
        start_weather(patch)
        if finish_review:
            from pyracast.hosted_weather.models import WeatherGridChange, WeatherGridDisposition

            WeatherGridDisposition.objects.create(
                change=WeatherGridChange.objects.get(disposition__isnull=True),
                actor=User.objects.get(username="grid-operator"),
                reason="cause_unknown",
                reviewed_at=clock.now,
            )
        observations = observation_digests()
        a, operator, admin, reviews = _run_history(
            history, clock, patch, market if publications else None
        )
        last = (
            _directory_history(history, clock, market, a, operator)
            if history.startswith("directory_")
            else None
        )
        if history != "established":
            result = _snapshot_twin(
                a,
                operator,
                admin,
                reviews,
                market,
                provider,
                weather_calls,
                observations,
                history,
                finish_review=finish_review,
                publications=publications,
            )
            if last:
                _purge_reader(a, clock)
                _purge_reader(last, clock)
                assert DirectoryNameNotice.objects.exists()
            return None, result
        alone = _snapshot_twin(
            a,
            operator,
            admin,
            reviews,
            market,
            provider,
            weather_calls,
            observations,
            history,
            finish_review=finish_review,
            publications=publications,
            together=False,
        )
        together = _snapshot_twin(
            a,
            operator,
            admin,
            reviews,
            market,
            provider,
            weather_calls,
            observations,
            history,
            finish_review=finish_review,
            publications=publications,
            together=True,
        )
        return alone, together


def _twin(
    history: str, *, finish_review: bool = False, publications: bool = False
) -> dict[str, Any]:
    reference, result = _histories(history, finish_review=finish_review, publications=publications)
    assert reference is None
    return result


def _attempts(a: Applicant, market: Market, history: str) -> dict[str, Any]:
    catalogue = "power-plant-list-by-organization-id"
    shared = [item for _, item in market.calls if item.endpoint == catalogue]
    assert len(shared) == 1
    assert shared[0].status == 200
    calls = [
        item
        for plant, item in market.calls
        if item.endpoint != catalogue
        and (plant == a.plant.pk or (plant is None and item.identity in (71, 91, 701)))
    ]
    assert market.sign_ins
    assert calls
    (failure,) = [item for item in calls if item.status == 503]
    assert failure.at == market.opening
    assert not failure.retry
    assert any(
        item.period == failure.period
        and item.retry
        and item.status == 200
        and item.at == RETRY_TIME
        for item in calls
    )
    if history in ("north-first", "south-first"):
        from pyracast.metering.models import MeterCollection

        assert (
            MeterCollection.objects.filter(eic=CODE, source_kind="realtime_generation").count() == 1
        )
        purchases = [
            item
            for owner, item in market.calls
            if owner is None
            and item.kind == "acquire_meter_period"
            and item.period == failure.period
            and item.opportunity == failure.opportunity
            and item.status == 200
        ]
        assert len(purchases) == 1
        assert failure.period is not None
        failure_day = datetime.fromisoformat(failure.period[0]).date()
        shared_receipt = MeterReceipt.objects.select_related("edition__publication").get(
            request__product="realtime_generation",
            request__provider_identifier=71,
            request__wire_start_day=failure_day,
            request__wire_end_day=failure_day,
            acquired_at=RETRY_TIME,
            outcome="admitted",
        )
        assert shared_receipt.edition is not None
        north_snapshot = EpiasSnapshot.objects.select_related("job").get(
            connection__plant=a.plant,
            source_kind="realtime_generation",
            target_date=failure_day,
        )
        assert north_snapshot.complete
        assert north_snapshot.job.receipt_id == shared_receipt.pk
        assert north_snapshot.meter_publication_id == shared_receipt.edition.publication.pk
        acquired = [
            (item.endpoint, item.identity, item.period, item.opportunity, item.page)
            for owner, item in market.calls
            if owner is None and item.kind == "acquire_meter_period" and item.status == 200
        ]
        assert len(acquired) == len(set(acquired))
        assert all(
            item.identity == 71
            for _, item in market.calls
            if item.kind == "acquire_meter_period" and item.period
        )
    if history == "connected":
        admissions = [
            item
            for _, item in market.calls
            if item.at == CONNECTION_TIME and item.period == failure.period
        ]
        assert admissions[0].identity == 82
        assert admissions[0].status == 200
        assert admissions.index(failure) > 0
        for identity in (71, 82):
            dates = [
                datetime.fromisoformat(item.period[0]).date()
                for _, item in market.calls
                if item.endpoint == "realtime-generation"
                and item.identity == identity
                and item.at == CONNECTION_TIME
                and item.period
            ]
            assert len(dates) == LIVE_METER_DAYS
            assert set(dates) == {
                MORNING.date() - timedelta(days=n) for n in range(1, LIVE_METER_DAYS + 1)
            }
        assert any(
            item.identity == 82 and item.period and item.at > MORNING + timedelta(days=1)
            for _, item in market.calls
        )
    platform = [
        item
        for owner, item in market.calls
        if owner is None and item.kind == "refresh_market_directory"
    ]
    assert [item.endpoint for item in platform if item.at < CONNECTION_TIME] == [
        "powerplant-list",
        "injection-quantity-powerplant-list",
    ]
    assert not any(item.endpoint.endswith("powerplant-list") for item in calls)
    if history not in ("former", "warm"):
        assert not any(item.at < CONNECTION_TIME for item in calls)
    from pyracast.metering.models import ScheduleDiscoveryJob

    traffic = market.traffic_for(a.plant.pk)
    assert not traffic["directory"]
    assert traffic["publications"]
    assert all(
        call.kind in ("discover_first_kgup", "collect_first_kgup") for call in traffic["schedules"]
    )
    private_schedules = [call for call in traffic["schedules"] if call.endpoint != catalogue]
    assert failure in traffic["periods"]
    assert traffic["retries"]
    discoveries = list(
        ScheduleDiscoveryJob.objects.filter(connection_revision__connection__plant=a.plant)
        .order_by("connection_revision__revision", "pk")
        .values_list("connection_revision__revision", "status", "last_error", "attempts")
    )
    assert discoveries
    applications = list(
        PlantCodeProposal.objects.filter(plant=a.plant, realtime_edition__isnull=False)
        .order_by("pk")
        .values_list("eic", "outcome", "looked_up_at")
    )
    assert applications
    return {
        "plant_period": calls,
        "platform_directory": [(item.endpoint, item.retry, item.status) for item in platform],
        "private_applications": applications,
        "directory": [(item.endpoint, item.kind, item.retry, item.status) for item in platform],
        "market": [call for call in calls if not call.endpoint.endswith("powerplant-list")],
        "periods": traffic["periods"],
        "schedules": private_schedules,
        "schedule_discoveries": discoveries,
        "retries": traffic["retries"],
    }


def _forecast_message(a: Applicant, canonical: Comparison) -> dict[str, Any]:
    issues = MethodIssue.objects.filter(plant=a.plant, status="issued", mode="paid", origin="live")
    assert issues.exists(), list(MethodIssue.objects.values("status", "diagnostics"))
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=a.plant.region_id, scheduled_for=MORNING + timedelta(minutes=20)
    )
    assert delivery.status == "sent"
    assert delivery.prepared_message
    assert delivery.prepared_message["format"] == "xlsx"
    (message,) = [item for item in mail.outbox if a.recipient in item.recipients()]
    assert isinstance(message, EmailMultiAlternatives)
    assert message.extra_headers["Message-ID"] == message_id(delivery)
    assert message.body
    assert message.subject
    assert message.alternatives[0][0]
    assert message.attachments[0][1]
    mime = message.message()
    [(name, content, mime_type)] = message.attachments
    assert isinstance(content, bytes)
    assert mime["Message-ID"] == message_id(delivery)
    return {
        "attachments": [(canonical.text(str(name)), canonical.workbook(content), mime_type)],
        "subject": canonical.text(str(message.subject)),
        "text": canonical.text(str(message.body)),
        "html": canonical.text(str(message.alternatives[0][0])),
        "headers": [
            [(key, canonical.text(str(value))) for key, value in part.items()]
            for part in mime.walk()
        ],
        "addresses": (message.from_email, message.to, message.cc, message.bcc),
    }


def _comparison_workbook(a: Applicant, canonical: Comparison) -> tuple[str, dict[str, str]]:
    day = (MORNING.date() + timedelta(days=1)).isoformat()
    export = a.client.get(
        a.url + "performance/export/",
        {
            "start_date": day,
            "end_date": day,
        },
    )
    assert export.status_code == 200, export.content[:200]
    workbook = load_workbook(BytesIO(export.content), read_only=True)
    hourly = list(workbook.worksheets[1].values)[1:]
    assert hourly
    assert any(
        isinstance(row[2], (float, int)) and row[2] > 0 and row[3] is not None for row in hourly
    )
    return canonical.text(export["Content-Disposition"]), canonical.workbook(export.content)


@pytest.fixture(scope="session")
def solo_run(
    tmp_path_factory: pytest.TempPathFactory, worker_id: str
) -> Callable[[], dict[str, Any]]:
    # Build the reference under the same per-test clock, network guard and workbook fixture.
    def build() -> dict[str, Any]:
        reference, result = _histories("alone")
        assert reference is None
        return result

    return shared_baseline("solo_run", build, tmp_path_factory.getbasetemp().parent, worker_id)


@pytest.fixture(scope="session")
def warm_run(
    tmp_path_factory: pytest.TempPathFactory, worker_id: str
) -> Callable[[], dict[str, Any]]:
    return shared_baseline(
        "warm_run", lambda: _twin("warm"), tmp_path_factory.getbasetemp().parent, worker_id
    )


def _with_existing_feed(baseline: dict[str, Any], *, first_pending: int = 0) -> dict[str, Any]:
    # A purged first approval leaves a platform feed. Only the console estimate changes.
    from django.core.signing import Signer

    from pyracast.hosted_weather.capacity import estimated_weight, item_spec
    from pyracast.hosted_weather.models import WeatherTerms
    from pyracast.hosted_weather.plan import feed_entry_plan

    today = MORNING.date()
    plan = feed_entry_plan(today - timedelta(days=365), today, TIMEZONE, CONNECTION_TIME)
    terms = WeatherTerms()
    calls = len(plan)
    weight = sum((estimated_weight(terms, item_spec(item.kind)) for item in plan), Decimal(0))
    en_calls = f"{calls:,}"
    en_weight = f"{weight.normalize():,}"
    tr_calls = en_calls.replace(",", ".")
    tr_weight = en_weight.replace(",", ".")
    signer = Signer(salt="weather-extension-preview")
    token_pattern = re.compile(r'name="weather_preview_token" value="([^"]+)"')
    reviews = [page.copy() for page in baseline["reviews"]]
    for pending in reviews[first_pending:2]:
        for language, cold, covered in (
            (
                "en",
                "Approving opens ongoing weather collection for this location: "
                f"about {en_calls} initial weather requests, then daily published runs. "
                f"{en_calls} calls ({en_weight} weight) Rolling usage limit applies.",
                "Weather collection is already active for this location "
                "(0 additional initial calls). 0 calls (0 weight)",
            ),
            (
                "tr",
                "Onaylama bu konum için sürekli hava verisi toplamay\u0131 başlat\u0131r: "
                f"yaklaş\u0131k {tr_calls} başlang\u0131ç isteği ve ard\u0131ndan "
                "günlük yay\u0131mlanan çal\u0131şmalar. "
                f"{tr_calls} çağr\u0131 ({tr_weight} ağ\u0131rl\u0131k) Kayan kullan\u0131m "
                "s\u0131n\u0131r\u0131 geçerli.",
                "Bu konum için hava verisi toplama zaten etkin "
                "(0 ek başlang\u0131ç çağr\u0131s\u0131). 0 çağr\u0131 (0 ağ\u0131rl\u0131k)",
            ),
        ):
            assert pending[language].count(cold) == 1
            html = pending[language].replace(cold, covered)
            tokens = token_pattern.findall(html)
            assert len(tokens) == 1
            preview = signer.unsign_object(tokens[0])
            assert preview["entry"] == calls
            replaced = signer.sign_object(preview | {"entry": 0}, compress=True)
            pending[language] = html.replace(
                f'name="weather_preview_token" value="{tokens[0]}"',
                f'name="weather_preview_token" value="{replaced}"',
            )
    return baseline | {"reviews": reviews}


@pytest.mark.parametrize(
    "history", ["connected", "owner", "earlier", "later", "former", "north-first", "south-first"]
)
def test_private_results_survive_neighboring_plant_histories(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    stable_workbook: None,
    solo_run: Callable[[], dict[str, Any]],
    warm_run: Callable[[], dict[str, Any]],
    history: str,
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    # Compare the same public feed age with and without a former subscriber.
    baseline = warm_run() if history == "former" else solo_run()
    reference, together = _histories(history)
    assert reference is None
    if history == "former":
        baseline = _with_existing_feed(baseline)
    assert baseline.keys() == together.keys()
    for key, expected in baseline.items():
        assert expected == together[key], key


def test_archive_age_and_a_previous_purge_leave_public_results_unchanged(
    monkeypatch: pytest.MonkeyPatch, stable_workbook: None
) -> None:
    day = local_day(-1)
    answers = []
    for history in ("empty", "retained", "purged"):
        call_command("flush", verbosity=0, interactive=False)
        if history != "empty":
            neighbor, other = make_plant(monkeypatch, label="neighbor")
            _archive_plan(other, day, NOW - timedelta(minutes=33), 22)
            trash_region(Member(neighbor.member), neighbor.tenant.pk, other.region_id)
            if history == "purged":
                assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
        assert OfficialScheduleSnapshot.objects.count() == int(history == "retained")
        system, plant = make_plant(monkeypatch, label="control")
        acquisition((plant.current_configuration, provider(system, plant)), day=day)
        age = timedelta(hours=19 if history == "retained" else 1, minutes=13)
        _archive_plan(plant, day, NOW - age, 12)
        a = Applicant(system.member, system.tenant, client_for(system.member), plant)
        query = {
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "plan_mode": "live",
            "plan_source": "first_kgup",
        }
        plan = a.client.get(a.url + "performance/", query)
        assert plan.status_code == 200
        _assert_plan_day(plan.content, 12)
        export = a.client.get(a.url + "performance/export/", query)
        assert export.status_code == 200
        production = a.client.get(
            a.url + "production/", {"start_date": day.isoformat(), "end_date": day.isoformat()}
        )
        assert production.status_code == 200
        _assert_market_readings(production.content)
        assert production.json()["intervals"][0]["can_edit"]
        canonical = comparison_for(a, system.admin)
        answers.append(
            (
                canonical.response(plan.content),
                canonical.response(production.content),
                canonical.workbook(export.content),
            )
        )
    assert answers[0] == answers[1] == answers[2]


def test_a_new_history_at_a_covered_point_leaves_the_first_plant_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    stable_workbook: None,
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    alone, together = _histories("established")
    assert alone is not None
    assert alone.keys() == together.keys()
    for key, expected in alone.items():
        assert expected == together[key], key


def _switch_twins() -> tuple[dict[str, Any], dict[str, Any]]:
    from pyracast.accounts.authorization import Platform
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.plant_codes import remove_code
    from pyracast.orchestration.onboarding import reconcile_production
    from tests.support.meter_periods import Meter, detach

    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = Market(clock)
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=httpx.MockTransport(market.respond)) as http,
    ):
        control_run(patch, clock)
        sample_meter_horizon(patch)
        seed_services()
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        patch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        start_weather(patch)
        weather_calls = weather_attempts(patch, clock)
        a, operator, _, reviews = _run_history("alone", clock, patch)
        shared = observation_digests()
        purchases = list(weather_calls)
        before = comparison_for(a, operator)
        message = _forecast_message(a, before)
        workbook = _comparison_workbook(a, before)
        issues = list(MethodIssue.objects.filter(plant=a.plant).order_by("pk").values())
        _creation_step(100)
        state = a.code()
        checking = a.code(operation="propose", code=OTHER_CODE, expected_version=state["version"])
        drain(clock)
        matched = a.code()
        assert matched["proposal"]["state"] == "found"
        proposal_id = checking["proposal"]["id"]
        from tests.support.support_visits import operator_session

        admin = operator_session(operator)
        results: list[dict[str, Any]] = []
        for together in (False, True):
            with (
                copied_history(
                    market,
                    provider=provider,
                    weather_calls=weather_calls,
                    clients=(a.client, admin),
                )
                if not together
                else nullcontext()
            ):
                caches["throttle"].clear()
                branch_a = replace(
                    a, plant=Plant.objects.get(pk=a.plant.pk), responses=a.responses.copy()
                )
                branch_reviews = [page.copy() for page in reviews]
                branch_before = comparison_for(branch_a, operator)
                if together:
                    b = applicant("South", OTHER_CODE, FIRST_DAY)
                    drain(clock)
                    b.approve(operator)
                    attach(patch, b.plant, operator, clock.now, Meter(82, code=OTHER_CODE))
                attempts = [
                    attempt
                    for plant, attempt in market.calls
                    if plant == branch_a.plant.pk
                    or (plant is None and attempt.identity in (71, 91, 701))
                ]
                current = branch_a.code()
                assert current == matched
                branch_a.code(
                    409,
                    operation="connect",
                    proposal_id=proposal_id,
                    expected_version=checking["version"],
                )
                accepted = branch_a.code(
                    operation="connect",
                    proposal_id=proposal_id,
                    expected_version=matched["version"],
                )
                assert accepted["proposal"]["state"] == "accepted"
                snapshots = []
                for step in (
                    "enabled",
                    "suspended",
                    "held",
                    "bin",
                    "restored",
                    "released",
                    "purged",
                ):
                    if together:
                        if step == "suspended":
                            suspended = decide_review(
                                operator, b.plant.region_id, "suspend", reason="Check readings"
                            )
                            assert suspended
                        elif step == "held":
                            b.approve(operator)
                            detach(patch, b.plant, operator, clock.now)
                        elif step == "bin":
                            b.bin()
                        elif step == "restored":
                            b.restore()
                        elif step == "released":
                            remove_code(
                                Platform(operator),
                                b.tenant.pk,
                                b.plant.region_id,
                                b.plant.pk,
                                OTHER_CODE,
                                plant_code_state(b.plant).version,
                            )
                        elif step == "purged":
                            b.bin()
                            purged = purge_expired(clock.now + timedelta(days=31))
                            assert purged["plants"] == 1
                    current = branch_a.code()
                    assert current == accepted
                    repeated = branch_a.code(
                        operation="connect",
                        proposal_id=proposal_id,
                        expected_version=matched["version"],
                    )
                    assert repeated == accepted
                    branch_a.code(
                        409,
                        operation="withdraw",
                        proposal_id=proposal_id,
                        expected_version=checking["version"],
                    )
                    branch_reviews.append(_review(branch_a, admin, operator))
                    snapshots.append(comparison_for(branch_a, operator).snapshot())
                assert attempts == [
                    attempt
                    for plant, attempt in market.calls
                    if plant == branch_a.plant.pk
                    or (plant is None and attempt.identity in (71, 91, 701))
                ]
                assert (
                    list(MethodIssue.objects.filter(plant=branch_a.plant).order_by("pk").values())
                    == issues
                )
                exported = _comparison_workbook(branch_a, branch_before)
                assert exported == workbook
                assert _forecast_message(branch_a, comparison_for(branch_a, operator)) == message
                after = observation_digests()
                assert {key: after[key] for key in shared} == shared
                assert weather_calls == purchases
                assert purchases
                assert reconcile_production() == [proposal_id]
                assert branch_a.code()["connection"]["code"] == OTHER_CODE
                results.append(
                    {
                        "weather": weather_calls.copy(),
                        "records": snapshots,
                        "code": branch_a.responses.copy(),
                        "reviews": branch_reviews,
                        "calls": attempts,
                        "mail": message,
                        "xlsx": workbook,
                    }
                )
        return results[0], results[1]


def _count_prefix_runs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    count = [0]
    run_history = _run_history

    def tracked(
        history: str,
        clock: Clock,
        patch: pytest.MonkeyPatch | None = None,
        publications: Market | None = None,
        *,
        archive_plan: bool = True,
    ) -> tuple[Applicant, User, Client, list[dict[str, Any]]]:
        count[0] += 1
        return run_history(history, clock, patch, publications, archive_plan=archive_plan)

    monkeypatch.setattr(f"{__name__}._run_history", tracked)
    return count


def test_code_wait_keeps_live_service_and_local_answers_identical(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    prefix_runs = _count_prefix_runs(monkeypatch)
    baseline, together = _switch_twins()
    assert prefix_runs == [1]
    for key, expected in baseline.items():
        assert together[key] == expected, key


def test_manual_days_in_another_workspace_do_not_change_available_weather(
    weather: WeatherScenario,
) -> None:
    from pyracast.accounts.models import Membership
    from pyracast.hosted_weather.models import WeatherHistorySettings
    from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus, MeterRequirement
    from pyracast.method_forecasts.inputs import visible_weather_snapshot
    from pyracast.method_forecasts.operator import store_facts
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.openmeteo.access import Mode
    from pyracast.openmeteo.series import Model
    from pyracast.plants.production_changes import ObservationInput
    from tests.support.method_issues import capacity_of
    from tests.support.production_files import enter_observations
    from tests.support.weather_loads import (
        ANNUAL_FLOOR,
        AS_OF,
        DAY,
        HOUR,
        TODAY,
        WEATHER_ACTOR,
        WeatherKey,
        complete_horizon,
        midnight,
        request_key,
        seed_held,
    )

    day = TODAY - 7 * DAY
    first = day - 7 * DAY
    missing = WeatherKey(Model.ICON_GLOBAL, midnight(day))

    def purchases(neighbor: bool) -> tuple[list[WeatherKey], set[object]]:
        call_command("flush", verbosity=0, interactive=False)
        seed_services()
        weather.clock.now = AS_OF
        weather.requests.clear()
        weather.client, weather.admin = verified_admin()
        WeatherHistorySettings.objects.get_or_create()
        from tests.support.job_states import fail_meter_requirements
        from tests.support.workspace_isolation import sample_meter_horizon

        a = weather.plant("North", first=first)
        with pytest.MonkeyPatch.context() as patch:
            sample_meter_horizon(patch)
            link = weather.connect(a, measured=False)
        fail_meter_requirements(
            MeterRequirement.objects.filter(
                period__collection__metersubscription__connection=link,
                status="pending",
            ),
            now=weather.clock.now,
            mode="sent_failure",
            extra_live_due=lambda *_: False,
            competing=(),
            expect_next=None,
        )
        EpiasCollectionJob.objects.filter(connection=link).update(status=EpiasJobStatus.FAILED)
        facts = store_facts(
            weather.admin,
            a,
            1000,
            first,
            "Site survey",
            expected_revision=0,
            region_revision=a.region.revision,
        )
        seed_held(a, complete_horizon(ANNUAL_FLOOR) - {missing})
        site = past_weather_site(
            a, facts, capacity_of(a), weather.clock.now, Mode.PAID, "net_export"
        )
        before = visible_weather_snapshot(site, as_of=weather.clock.now)
        assert before
        if neighbor:
            b = weather.plant("South", first=first, reference_days=(day,))
            tenant_id = b.region.tenant_id
            member = Membership.objects.get(tenant_id=tenant_id).user
            start = midnight(day) + 9 * HOUR
            assert b.current_configuration_id is not None
            enter_observations(
                Member(member),
                tenant_id,
                b.region_id,
                b.pk,
                configuration_id=b.current_configuration_id,
                unit="MWh",
                observations=[ObservationInput(start, start + HOUR, Decimal(1), "valid")],
            )
            from pyracast.plants.models import CalibrationRun, CalibrationStatus
            from pyracast.plants.training import run_calibration

            for run in CalibrationRun.objects.filter(plant=b, status=CalibrationStatus.PENDING):
                completed = run_calibration(run.pk)
                assert completed
        for _ in range(2):
            weather.reconcile()
        for message in weather.publish():
            assert message.actor_name == WEATHER_ACTOR
            weather.deliver(message.args[0])
        together = visible_weather_snapshot(site, as_of=weather.clock.now)
        calls = [request_key(request) for _, request in weather.requests]
        if calls:
            assert calls == [missing]
            assert len(together) == len(before) + 1
            assert set(before) < set(together)
            (added,) = set(together) - set(before)
            assert (added.member.value, added.first_hour, added.kind) == (
                missing.model,
                missing.first_hour,
                missing.kind,
            )
        return calls, set(together)

    alone = purchases(False)
    together = purchases(True)
    assert alone[0] == together[0]
    assert alone[0] == [missing]
    assert alone[1] == together[1]


def test_a_new_workspace_projects_public_hours_without_the_previous_holders_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.metering.jobs import run_epias_job
    from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot, MeterSubscription
    from pyracast.trash import RETENTION, purge_expired, trash_region
    from tests.support.domain import NOW
    from tests.support.meter_acquisition import install_store
    from tests.support.metering import connect, day_data, run_admitted_epias_job
    from tests.support.plant_operations import make_plant
    from tests.support.workspace_isolation import retained_market_rows

    store = install_store(monkeypatch)
    marker = "leaving-workspace-742"
    outgoing, first = make_plant(monkeypatch, label=marker)
    source = connect(first, outgoing.admin)
    job = EpiasCollectionJob.objects.filter(connection=source).latest("target_date")
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=NOW)
    previous = EpiasSnapshot.objects.get(job=job)
    assert len(store.receipts) == 1
    assert marker not in repr(store.receipts)
    retained = retained_market_rows()
    assert marker not in retained
    trash_region(Member(outgoing.member), outgoing.tenant.pk, first.region_id)
    assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 1}
    assert not MeterSubscription.objects.exists()
    assert not EpiasSnapshot.objects.exists()
    assert retained_market_rows() == retained

    incoming, second = make_plant(monkeypatch, label="new-customer")
    at = NOW + RETENTION + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    linked = connect(second, incoming.admin)
    replacement = EpiasCollectionJob.objects.get(
        connection=linked, requirement_id=job.requirement_id
    )
    assert run_epias_job(replacement.pk, now=at)
    projected = EpiasSnapshot.objects.get(job=replacement)
    assert projected.pk != previous.pk
    assert projected.connection_id != previous.connection_id
    assert projected.configuration_id == second.current_configuration_id
    assert projected.readings == previous.readings
    assert projected.collected_at == previous.collected_at
    assert projected.available_at >= at > previous.available_at
    assert marker not in repr(projected.provider_plant)
    assert retained_market_rows() == retained
    assert len(store.receipts) == 1

    from pyracast.metering import acquisition
    from pyracast.metering.models import MeterCollection, MeterRequirement, MeterTransmission
    from pyracast.metering.requirements import schedule_night
    from tests.support.meter_acquisition import FixtureMeter
    from tests.support.metering import NEXT_NIGHT

    trash_region(Member(incoming.member), incoming.tenant.pk, second.region_id)
    assert purge_expired(at + RETENTION) == {"regions": 1, "plants": 1}
    assert not MeterSubscription.objects.exists()
    assert not EpiasCollectionJob.objects.exists()
    night = NEXT_NIGHT + 2 * RETENTION + timedelta(days=1)
    due = schedule_night(MeterCollection.objects.get().pk, night)
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: FixtureMeter(day_data))
    acquisition.acquire_meter_period(due[0], now=night, admit=lambda *_: True)
    assert MeterRequirement.objects.get(pk=due[0]).status == "completed"
    assert MeterTransmission.objects.filter(requirement_id=due[0], status="settled").count() == 1
    assert len(store.receipts) == 2
    assert not EpiasCollectionJob.objects.exists()
    assert not EpiasSnapshot.objects.exists()
    assert marker not in retained_market_rows()


def test_site_recheck_and_weather_withdrawal_preserve_workspace_isolation_and_inverse_purge(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    from tests.support.workspace_isolation import withdrawal_twin

    assert withdrawal_twin(monkeypatch, settings, peer=False) == withdrawal_twin(
        monkeypatch, settings, peer=True
    )


def test_grid_changes_and_dispositions_never_alter_customer_service_or_leak(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    stable_workbook: None,
    warm_run: Callable[[], dict[str, Any]],
) -> None:
    from pyracast.hosted_weather.models import WeatherGridChange, WeatherGridDisposition
    from tests.support.workspace_isolation import rows_as_json

    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    expected = _with_existing_feed(warm_run())
    actual = _twin("former", finish_review=True)
    for key in expected.keys() - {"observations"}:
        assert actual[key] == expected[key], key
    assert expected["observations"].items() < actual["observations"].items()
    assert len(actual["observations"]) == len(expected["observations"]) + 1
    assert WeatherGridChange.objects.count() == WeatherGridDisposition.objects.count() == 2
    customer = json.dumps(actual["responses"], default=str)
    assert not any(
        word in customer
        for word in (
            "grid_change",
            "history_checked",
            "cause_unknown",
            "icon_global",
            "grid-operator",
            "weather-grid",
            "contract_sha256",
            "provenance_sha256",
        )
    )
    plant = Plant.objects.get()
    member = User.objects.get(username="North")
    private = (plant.name, member.email)
    before_purge = observation_digests()
    assert actual["observations"].items() <= before_purge.items()
    trash_region(Member(member), plant.region.tenant_id, plant.region_id)
    assert purge_expired(timezone.now() + timedelta(days=31)) == {"regions": 1, "plants": 1}
    assert not Plant.objects.exists()
    assert observation_digests() == before_purge
    retained = json.dumps(rows_as_json(frozenset(before_purge)), default=str)
    assert not any(value in retained for value in private)


def test_workspace_comparison_detects_a_foreign_region_using_the_plants_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.regions.models import Region
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    a = Applicant(system.member, system.tenant, Client(), plant)
    b = make_system(label="other")

    def regions() -> set[int]:
        return {row["id"] for row in comparison_for(a, system.admin).rows[Region]}

    @transaction.atomic
    def cross_link() -> None:
        Region.objects.filter(pk=b.region.pk).update(approved_binding=system.binding)
        assert regions() == {system.region.pk, b.region.pk}

    assert regions() == {system.region.pk}
    with pytest.raises(IntegrityError, match="region_approved_binding_fk"):
        cross_link()


def test_plant_code_restore_and_notice_authority_are_isolated_across_workspaces(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    from pyracast.accounts.models import Membership, OutboundMail, WorkspaceRole

    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = Market(clock)
    with httpx.Client(transport=httpx.MockTransport(market.respond)) as http:
        control_run(monkeypatch, clock)
        sample_meter_horizon(monkeypatch)
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        held_weather()
        a, operator, _, _ = _run_history("alone", clock)
        before = comparison_for(a, operator).snapshot()
        workbook = _comparison_workbook(a, comparison_for(a, operator))
        message = _forecast_message(a, comparison_for(a, operator))
        attempts = [
            item
            for plant, item in market.calls
            if plant == a.plant.pk or (plant is None and item.identity in (71, 91, 701))
        ]
        _creation_step(100)
        b = applicant("South", OTHER_CODE, FIRST_DAY)
        Membership.objects.create(tenant=b.tenant, user=a.member, role=WorkspaceRole.VIEWER)
        combined = comparison_for(a, operator)
        assert {row["tenant_id"] for row in combined.rows[Membership]} == {a.tenant.pk}
        assert combined.snapshot() == before
        drain(clock)
        b.confirm()
        b.approve(operator)
        drain(clock)
        assert b.code()["connection"]["state"] == "connected"
        b.code(operation="propose", code=CODE, expected_version=b.code()["version"])
        b.bin()
        b.restore()
        assert b.code()["proposal"]["code"] == CODE
        drain(clock)
        b.confirm()
        drain(clock)
        connected = b.code()
        assert connected["connection"]["state"] == "connected"
        assert connected["connection"]["code"] == CODE
        assert connected["proposal"]["state"] == "none"
        b.bin()
        assert purge_expired(clock.now + timedelta(days=31))["plants"] == 1
        assert not PlantCodeProposal.objects.filter(plant_id=b.plant.pk).exists()
        assert not OutboundMail.objects.filter(recipient=b.member.email).exists()
        assert comparison_for(a, operator).snapshot() == before
        assert attempts == [
            item
            for plant, item in market.calls
            if plant == a.plant.pk or (plant is None and item.identity in (71, 91, 701))
        ]
        assert _forecast_message(a, comparison_for(a, operator)) == message
        exported = _comparison_workbook(a, comparison_for(a, operator))
        assert exported == workbook


def test_shared_addresses_and_subject_ids_do_not_cross_an_interrupted_plant_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from allauth.account.models import EmailAddress

    from pyracast.accounts.models import (
        Membership,
        OutboundMail,
        WorkspaceAdminChange,
        WorkspaceRole,
    )
    from pyracast.accounts.operations import reassign_workspace_admin
    from pyracast.metering.models import EicVerification
    from pyracast.notifications.models import ReminderSchedule
    from pyracast.purge_warning import warn_before_purge
    from pyracast.regions.models import AuditEvent, Region

    call_command("flush", verbosity=0, interactive=False)
    clock = Clock(CONNECTION_TIME)
    control_run(monkeypatch, clock)
    _, operator = verified_admin()
    _creation_step(0)
    a = applicant("North", CODE, FIRST_DAY)
    b = applicant("South", OTHER_CODE, FIRST_DAY)
    Membership.objects.create(tenant=b.tenant, user=a.member, role=WorkspaceRole.VIEWER)
    b.bin()
    b.restore()
    b.bin()
    assert warn_before_purge(clock.now + timedelta(days=24)) == 1
    warning = OutboundMail.objects.get(plant=b.plant)
    assert warning.recipient_user_id == b.member.pk
    for member, address in ((b.member, "changed@example.com"), (a.member, warning.recipient)):
        EmailAddress.objects.filter(user=member).update(email=address)
        member.email = address
        member.save(update_fields=["email"])
    before = comparison_for(a, operator).snapshot()
    assert reassign_workspace_admin(
        operator, b.tenant.pk, a.member.pk, expected_admin_id=b.member.pk
    )
    change = WorkspaceAdminChange.objects.get()
    assert change.pk == a.plant.region_id == AuditEvent.objects.earliest("pk").pk
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region_id=b.plant.region_id, defaults={"effective_from": clock.now}
    )
    sentinel = "private-southern-forecast"
    NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=clock.now,
        available_at=clock.now,
        preparation_deadline=clock.now,
        region_revision=1,
        prepared_message={"format": "plain", "body": sentinel},
    )
    neighbor = comparison_for(b, operator).snapshot()
    assert sentinel in json.dumps(neighbor)
    assert len(neighbor[OutboundMail._meta.label]) == 3
    assert comparison_for(a, operator).snapshot() == before
    proposals = list(PlantCodeProposal.objects.filter(plant=b.plant).values_list("pk", flat=True))
    assert len(proposals) == 2
    due = clock.now + timedelta(days=31)
    with monkeypatch.context() as cut:
        cut.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 2)
        assert purge_expired(due)["regions"] == 0
    scrubbed = OutboundMail.objects.get(pk=warning.pk)
    assert (scrubbed.recipient, scrubbed.context, scrubbed.recipient_user_id) == ("", {}, None)
    assert (scrubbed.plant_id, scrubbed.audit_event_id, scrubbed.tenant_id) == (None, None, None)
    assert comparison_for(a, operator).snapshot() == before
    assert purge_expired(due)["regions"] == 1
    assert not Region.objects.filter(pk=b.plant.region_id).exists()
    assert not PlantCodeProposal.objects.filter(pk__in=proposals).exists()
    assert not EicVerification.objects.filter(lookup_id__in=proposals).exists()
    assert not NotificationDelivery.objects.filter(schedule_id=schedule.pk).exists()
    assert sentinel not in json.dumps(rows_as_json(frozenset(database_fingerprint())))
    assert comparison_for(a, operator).snapshot() == before


def test_workspace_snapshot_follows_mail_subjects_and_not_shared_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.models import (
        PLANT_NOTICE_MAIL,
        Membership,
        OutboundMail,
        OutboundMailKind,
        WorkspaceAdminChange,
    )
    from pyracast.notifications.scheduler import enqueue_due
    from pyracast.regions.models import AuditEvent
    from tests.support.notification_groups import group
    from tests.support.notifications import SLOT
    from tests.support.plant_operations import make_plant

    a, plant = make_plant(monkeypatch, label="first")
    b, other = make_plant(monkeypatch, label="second")
    a.member.email = "common@example.com"
    a.member.save(update_fields=["email"])
    Membership.objects.create(tenant=b.tenant, user=a.member)
    identity = Applicant(a.member, a.tenant, Client(), plant)
    expected = set()
    for system, site in ((a, plant), (b, other)):
        change = WorkspaceAdminChange.objects.create(
            tenant=system.tenant, actor=a.admin, administrator=system.member
        )
        event = AuditEvent.objects.filter(region=system.region).latest("pk")
        deadline = NOW + timedelta(days=2)
        invitation = WorkspaceInvitation.objects.create(
            tenant=system.tenant,
            email="new@example.com",
            created_by=system.member,
            expires_at=deadline,
        )
        for kind, subject in [
            (OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED, change),
            (OutboundMailKind.WORKSPACE_ADMIN_RELEASED, change),
            (OutboundMailKind.PURGE_WARNING, event),
            (OutboundMailKind.PLANT_APPROVED, event),
            (OutboundMailKind.PLANT_REJECTED, event),
            (OutboundMailKind.PLANT_SUSPENDED, event),
            (OutboundMailKind.WORKSPACE_INVITATION, None),
            (OutboundMailKind.PASSWORD_CHANGED, None),
        ]:
            invited = kind == OutboundMailKind.WORKSPACE_INVITATION
            notice = kind in PLANT_NOTICE_MAIL
            intent = OutboundMail.objects.create(
                kind=kind,
                recipient=invitation.email if invited else a.member.email,
                language="en",
                created_at=NOW,
                available_at=NOW,
                expires_at=deadline,
                invitation=invitation if invited else None,
                recipient_user=a.member if notice else None,
                tenant_id=system.tenant.pk if notice else None,
                plant=site if notice else None,
                audit_event=event if notice else None,
                context={"subject_id": str(change.pk)} if subject is change else {},
            )
            if system is a and (subject or invited):
                expected.add(intent.pk)
    group(a, ["other@example.com"])
    enqueue_due(SLOT)
    NotificationDelivery.objects.filter(schedule__region=a.region).update(
        prepared_message={"format": "plain", "body": "No forecast", "subject": "Unavailable"}
    )
    canonical = comparison_for(identity, a.admin)
    assert {row["tenant_id"] for row in canonical.rows[Membership]} == {a.tenant.pk}
    assert set(canonical.ranks[OutboundMail]) == expected
    for intent_row in canonical.rows[OutboundMail]:
        canonical._embedded(OutboundMail, intent_row)
    [plain] = canonical.rows[NotificationDelivery]
    canonical._embedded(NotificationDelivery, plain)
    assert plain["prepared_message"]["body"] == "No forecast"


def test_equal_named_forecasts_and_exports_follow_the_current_workspace_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts import support
    from pyracast.accounts.models import Membership, SupportClosing, WorkspaceRole
    from tests.support.method_issues import FACTS, enrol_capacity, enroll, neutral_plant
    from tests.support.series_reads import ROWS, SeriesReads, company_plan, local_day
    from tests.support.support_visits import operator_in_visit, support_headers

    client = Client()
    reads = []
    for label, rows in [("north", ROWS), ("south", FACTS)]:
        system, plant = neutral_plant(monkeypatch, label=label)
        system.tenant.name = "Delta"
        system.tenant.save(update_fields=["name"])
        plant.name = "Ova"
        plant.save(update_fields=["name"])
        facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=rows)
        read = SeriesReads(system, plant, facts, client)
        plan = company_plan(read, -1, {12: 18}, priced=True)
        read.issue(-1, issued_at=plan.decision_at, power_mw=10)
        read.meter(-1, 8)
        reads.append(read)
    a, b = reads
    member = a.system.member
    other = Membership.objects.create(tenant=b.system.tenant, user=member)
    client.force_login(member)
    day = local_day(-1).isoformat()
    query = {"start_date": day, "end_date": day, "plan_mode": "live", "plan_source": "company"}
    for read, limit in [(a, 76), (b, 70)]:
        answer = read.read("performance", **query)
        assert answer["workspace_name"] == "Delta"
        result = answer["days"][0]
        assert result["forecast_basis"]["limit_mw"] == limit
        assert (result["plan_comparison"]["hours"][0]["savings"] is not None) == (read is a)
        download = client.get(read.path("performance/export"), query)
        tenant = read.system.tenant.pk
        site = read.plant.region_id
        assert f"w{tenant}-delta-p{site}-ova" in download["Content-Disposition"]
        sheet = load_workbook(BytesIO(download.content)).worksheets[-1]
        assert sheet["B1"].value == f"Delta (#{tenant})"
        assert sheet["B2"].value == f"Ova (#{site})"
        assert sheet["F8"].value == limit
    for region_id in (a.plant.region_id, b.plant.region_id):
        mixed = (
            f"/api/tenants/{a.system.tenant.pk}/regions/{region_id}/"
            f"plants/{b.plant.pk}/performance/export/"
        )
        refusal = client.get(mixed, query)
        assert refusal.status_code == 404
        assert "Content-Disposition" not in refusal
    before = b.forecast(-1)
    enrol_capacity(a.plant, a.system.admin, NOW)
    a.meter(-2)
    after = b.forecast(-1)
    assert after == before
    Membership.objects.filter(user=member, tenant=a.system.tenant).update(role=WorkspaceRole.VIEWER)
    performance = a.read("performance", **query)
    assert performance["days"][0]["plan_comparison"]["hours"][0]["savings"] is None
    other.delete()
    denied = client.get(b.path("performance/export"), query)
    assert denied.status_code == 403
    operator, visit = operator_in_visit(a.system.tenant)
    headers = support_headers(operator, visit)
    allowed = operator.get(a.path("performance/export"), query, headers=headers)
    assert allowed.status_code == 200
    support.close(visit, SupportClosing.LEFT)
    for response in (
        operator.get(a.path("performance/export"), query, headers=headers),
        operator.delete(
            f"/api/tenants/{a.system.tenant.pk}/regions/{a.plant.region_id}/", headers=headers
        ),
    ):
        assert response.status_code == 403
        assert response.json()["code"] == "support_ended"


def test_report_references_keep_digit_leading_names_and_adjacent_numbers() -> None:
    from pyracast.accounts.models import Tenant
    from pyracast.regions.models import Region

    report = Comparison(User(), {Tenant: [{"id": 2}], Region: [{"id": 1}]})
    assert report.text("pyracast-w2-west-p1-1-1-cam.xlsx") == "pyracast-w1-west-p1-1-1-cam.xlsx"
    report = Comparison(User(), {Tenant: [{"id": 1}], Region: [{"id": 27}]})
    assert report.text("pyracast-w1-west-p27-1-1-cam.xlsx") == "pyracast-w1-west-p1-1-1-cam.xlsx"
    assert report.text("West (#1) · Plant (#27)") == "West (#1) · Plant (#1)"


def test_shared_baseline_round_trips_plain_values_across_workers(
    tmp_path: Path,
) -> None:
    from pyracast.platform_admin.read_models import IssueAction

    sample: dict[str, Any] = {
        "bytes": b"xlsx-bytes",
        "datetime": MORNING,
        "date": FIRST_DAY,
        "decimal": Decimal("12.50"),
        "tuple": ("a", 1, None, True),
        "observations": {("table_a", "1"): "digest"},
        "nested": {"__type__": "literal", "list": [1, 2.5]},
        "waiting": (WaitingStep.PLAN_LINK_REVIEW,),
        "actions": (IssueAction(label="Review", url="/admin/plants/1/"),),
        "calls": [
            Attempt(
                endpoint="realtime-generation",
                identity=71,
                period=("2026-08-18T00:00:00+03:00", "2026-08-18T23:00:00+03:00"),
                retry=False,
                at=CONNECTION_TIME,
                status=200,
                page=1,
                kind="acquire_meter_period",
                attempt=1,
                opportunity=None,
                outcome="complete",
            )
        ],
    }
    assert decode_baseline(json.loads(json.dumps(encode_baseline(sample)))) == sample
    with pytest.raises(TypeError, match="Unsupported baseline value"):
        encode_baseline({"live": Plant()})

    builds = 0

    def build() -> dict[str, Any]:
        nonlocal builds
        builds += 1
        return sample

    first_worker = shared_baseline("unit_test_round_trip", build, tmp_path, "gw0")
    second_worker = shared_baseline("unit_test_round_trip", build, tmp_path, "gw1")
    assert first_worker() == sample
    assert second_worker() == sample
    assert builds == 1

    failed_attempts = 0

    def failing_then_succeeding() -> dict[str, Any]:
        nonlocal failed_attempts
        failed_attempts += 1
        if failed_attempts == 1:
            raise RuntimeError("baseline build failed")
        return sample

    failing_worker = shared_baseline("unit_test_failure", failing_then_succeeding, tmp_path, "gw0")
    recovery_worker = shared_baseline("unit_test_failure", failing_then_succeeding, tmp_path, "gw1")
    with pytest.raises(RuntimeError, match="baseline build failed"):
        failing_worker()
    assert not (tmp_path / "workspace_isolation_unit_test_failure.json").exists()
    assert not list(tmp_path.glob("workspace_isolation_unit_test_failure.json.*.tmp"))
    assert recovery_worker() == sample
    assert failing_worker() == sample
    assert failed_attempts == 2


@pytest.mark.parametrize("arrival", [(7, 8), (8, 7)])
@pytest.mark.parametrize("purge", [(7, 8), (8, 7)])
def test_meter_archive_survives_both_purge_orders_without_granting_a_new_plant_access(
    monkeypatch: pytest.MonkeyPatch,
    arrival: tuple[int, int],
    purge: tuple[int, int],
) -> None:
    month = date(2026, 10, 1)
    end = date(2026, 10, 31)

    def enter(identifier: int, label: str, *, days: int = 0) -> tuple[System, Plant]:
        system, plant = make_plant(monkeypatch, label=label)
        meter = Meter(identifier, identifier, CODE if identifier == 7 else OTHER_CODE)
        at = NOW + timedelta(days=days)
        monkeypatch.setattr(timezone, "now", lambda: at)
        link = attach(monkeypatch, plant, system.admin, at, meter)
        job = EpiasCollectionJob.objects.get(
            connection=link, target_date=month, source_kind="settlement_injection"
        )
        assert not EpiasSnapshot.objects.filter(connection=link).exists()
        assert run_admitted_epias_job(
            job.pk,
            now=at,
            fetch=lambda identity, start: replace(
                month_data(identity, start, end), collected_at=at
            ),
        )
        assert EpiasSnapshot.objects.filter(job=job).count() == 31
        return system, plant

    plants = {key: enter(key, f"initial-{key}") for key in arrival}
    edition = MeterEdition.objects.get(provider_identifier=7)
    start, stop = edition.period_start, edition.period_end
    cutoff = NOW + timedelta(hours=1)
    first, other = plants[7][1], plants[8][1]
    cold = dict(meter_hours_by_source(first, start, stop, cutoff).settlement)
    assert len(cold) == 744
    assert meter_hours_by_source(other, start, stop, cutoff).settlement == cold
    withdraw_meter_edition(
        plants[7][0].admin.pk,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        notice_reference="correction",
        notice_sha256="c" * 64,
        reason="First reading revoked",
        now=cutoff,
    )
    assert meter_hours_by_source(other, start, stop, cutoff).settlement == cold
    withdrawn = cold.pop(start)
    assert withdrawn == 1.5
    assert meter_hours_by_source(first, start, stop, cutoff).settlement == cold
    before = observation_digests()
    for key in purge:
        system, plant = plants[key]
        trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
        assert observation_digests() == before
    assert not EpiasSnapshot.objects.exists()
    assert not EpiasCollectionJob.objects.exists()
    _, later = enter(7, "returning", days=32)
    assert MeterSend.objects.count() == 2
    assert MeterEdition.objects.count() == 2
    assert edition.receipts.count() == 1
    assert meter_hours_by_source(later, start, stop, cutoff + timedelta(days=32)).settlement == cold
    assert before.items() <= observation_digests().items()


def _directory_twins(moments: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = Market(clock, settlement_id=91)
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=httpx.MockTransport(market.respond)) as http,
    ):
        control_run(patch, clock)
        sample_meter_horizon(patch)
        seed_services()
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        patch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        weather_calls = weather_attempts(patch, clock)
        start_weather(patch)
        observations = observation_digests()
        a, operator, admin, reviews = _run_history("directory_alone", clock, patch, None)
        results: dict[str, dict[str, Any]] = {}
        for index, history in enumerate(moments):
            fork = index + 1 < len(moments)
            with (
                copied_history(
                    market,
                    provider=provider,
                    weather_calls=weather_calls,
                    clients=(a.client, admin),
                )
                if fork
                else nullcontext()
            ):
                caches["throttle"].clear()
                branch_a = replace(
                    a, plant=Plant.objects.get(pk=a.plant.pk), responses=a.responses.copy()
                )
                last = _directory_history(history, clock, market, branch_a, operator)
                result = _snapshot_twin(
                    branch_a,
                    operator,
                    admin,
                    reviews,
                    market,
                    provider,
                    weather_calls,
                    observations,
                    history,
                    finish_review=False,
                    publications=False,
                )
                if last:
                    _purge_reader(branch_a, clock)
                    _purge_reader(last, clock)
                    assert DirectoryNameNotice.objects.exists()
                results[history] = result
        return results


def test_directory_purchases_belong_to_the_platform_across_workspace_purges(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    owners: list[int | None] = []
    respond = Market.respond

    def track(market: Market, request: httpx.Request) -> httpx.Response:
        reply = respond(market, request)
        if request.url.path.endswith("powerplant-list"):
            owners.append(market.calls[-1][0])
        return reply

    monkeypatch.setattr(Market, "respond", track)
    prefix_runs = _count_prefix_runs(monkeypatch)
    moments = ("directory_alone", "directory_acquiring", "directory_published", "directory_last")
    results = _directory_twins(moments)
    assert prefix_runs == [1]
    baseline = results["directory_alone"]
    assert owners
    assert set(owners) == {None}
    assert "platform_directory" in baseline["calls"]
    assert baseline["calls"]["platform_directory"]
    assert baseline["calls"]["private_applications"]
    assert baseline["calls"]["plant_period"]
    for moment in ("acquiring", "published", "last"):
        together = results[f"directory_{moment}"]
        for key, value in baseline.items():
            assert together[key] == value, (moment, key)


def test_meter_replacements_and_neighbor_corrections_leave_private_results_unchanged(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    alone = _twin("alone", publications=True)
    together = _twin("connected", publications=True)
    assert alone.keys() == together.keys()
    for key, expected in alone.items():
        assert together[key] == expected, key
    calls = alone["calls"]["market"]
    settlement = [c for c in calls if c.endpoint == "injection-quantity"]
    assert {c.identity for c in settlement} == {701}
    assert {c.outcome for c in settlement} >= {"complete", "partial", "empty"}
    assert max(c.page for c in settlement) > 1
    assert any(
        endpoint == "injection-quantity-powerplant-list" and kind == "refresh_market_directory"
        for endpoint, kind, _, _ in alone["calls"]["directory"]
    )
    assert any(c.endpoint == "realtime-generation" and c.identity == 71 for c in calls)
    assert len(alone["editions"]) == 4
    for response, expected_total in zip(alone["editions"], (36, 36, 36, 54), strict=True):
        (day,) = json.loads(response)["days"]
        assert day["complete"]
        assert day["total_mwh"] == expected_total


def _plan_twins(cases: tuple[tuple[str, bool], ...]) -> dict[tuple[str, bool], dict[str, Any]]:
    from tests.support.workspace_isolation import exercise_plan_decisions

    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = Market(clock)
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=httpx.MockTransport(market.respond)) as http,
    ):
        control_run(patch, clock)
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        patch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        held_weather()
        held = observation_digests()
        sample_meter_horizon(patch)
        a, operator, _, _ = _run_history("alone", clock, archive_plan=False)
        realtime_days = {
            datetime.fromisoformat(call.period[0]).date()
            for _, call in market.calls
            if call.endpoint == "realtime-generation" and call.period is not None
        }
        assert realtime_days
        assert min(realtime_days) == MORNING.date() - timedelta(days=LIVE_METER_DAYS)
        weather = {
            key: value
            for key, value in observation_digests().items()
            if key[0].startswith("hosted_weather_")
        }
        assert {key: weather[key] for key in held} == held
        assert sorted(table for table, _ in weather.keys() - held.keys()) == [
            "hosted_weather_morningopportunity",
            "hosted_weather_weatherfeed",
            "hosted_weather_weatherpointspend",
        ]
        results: dict[tuple[str, bool], dict[str, Any]] = {}
        for index, (order, purge) in enumerate(cases):
            fork = index + 1 < len(cases)
            with (
                copied_history(market, provider=provider, clients=(a.client,))
                if fork
                else nullcontext()
            ):
                caches["throttle"].clear()
                branch_a = replace(
                    a, plant=Plant.objects.get(pk=a.plant.pk), responses=a.responses.copy()
                )
                decisions = exercise_plan_decisions(branch_a, operator, market, order, purge=purge)
                retained = observation_digests()
                assert {
                    key: value
                    for key, value in retained.items()
                    if key[0].startswith("hosted_weather_")
                } == weather
                canonical = comparison_for(branch_a, operator)
                rows = canonical.snapshot()
                for table in (
                    "metering.ScheduleKnowledge",
                    "metering.ScheduleState",
                    "metering.ScheduleReceipt",
                    "metering.OfficialScheduleBasis",
                    "metering.OfficialScheduleHour",
                    "metering.OfficialScheduleSnapshot",
                ):
                    assert rows[table]
                results[(order, purge)] = {
                    "decisions": decisions,
                    "rows": rows,
                    "responses": {
                        path: canonical.response(body)
                        for path, body in branch_a.responses_for_day(
                            MORNING.date() + timedelta(days=1)
                        ).items()
                    },
                    "workbook": _comparison_workbook(branch_a, canonical),
                    "mail": _forecast_message(branch_a, canonical),
                    "manifest": _issued_manifest(
                        branch_a.plant,
                        MethodIssue.objects.filter(
                            plant=branch_a.plant, origin="live", status="issued"
                        )
                        .earliest("slot_at")
                        .slot_at,
                    ),
                }
        return results


def test_official_plan_decisions_and_requests_survive_neighbor_lifecycle_and_vetoes(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    prefix_runs = _count_prefix_runs(monkeypatch)
    results = _plan_twins((("alone", False), ("first", False), ("last", False)))
    assert prefix_runs == [1]
    alone = results[("alone", False)]
    for order in ("first", "last"):
        together = results[(order, False)]
        for key, value in alone.items():
            assert together[key] == value, key


def test_inverse_purge_of_neighbor_plan_evidence_preserves_remaining_workspace_and_shared_weather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    from pyracast.metering.models import ScheduleKnowledge, ScheduleReceipt, ScheduleState
    from tests.support.workspace_isolation import purge_plan_owner

    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    results = _plan_twins((("alone", False), ("first", True)))
    alone = results[("alone", False)]
    after = results[("first", True)]
    for key, value in alone.items():
        assert after[key] == value, key
    plant = Plant.objects.get()
    before = observation_digests()
    purge_plan_owner(plant)
    assert observation_digests() == before
    for model in (ScheduleReceipt, ScheduleState, ScheduleKnowledge):
        assert not model.objects.exists()


def test_one_settlement_download_is_recorded_separately_from_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.market_directory import request_directory_refresh
    from tests.support.meter_periods import Meter, second_plant
    from tests.support.metering import NEXT_NIGHT, connected

    system, _, link = connected(monkeypatch)
    neighbour = second_plant(system, monkeypatch)
    other = attach(monkeypatch, neighbour, system.admin, NOW, Meter(82, code=OTHER_CODE))
    EpiasCollectionJob.objects.update(status="succeeded")
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)

    def realtime_only(
        endpoint: str, _body: dict[str, Any], _now: datetime
    ) -> httpx.Response | None:
        if endpoint != "powerplant-list":
            return None
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": 7, "eic": CODE, "name": "Solar 7", "shortName": "7"},
                    {"id": 82, "eic": OTHER_CODE, "name": "Solar 82", "shortName": "82"},
                ]
            },
        )

    market = Market(Clock(night), scenario=realtime_only)
    with httpx.Client(transport=httpx.MockTransport(market.respond)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
        request_directory_refresh([DirectoryScope.REALTIME, DirectoryScope.SETTLEMENT], night)
        reconcile_directory_at(night)
    assert [owner for owner, _ in market.calls] == [None, None]
    [download] = [
        call for _, call in market.calls if call.endpoint == "injection-quantity-powerplant-list"
    ]
    assert (download.at, download.status) == (night, 200)
    link.refresh_from_db()
    other.refresh_from_db()
    assert (link.settlement_plant_id, other.settlement_plant_id) == (71, 82)
    assert (link.settlement_checked_at, other.settlement_checked_at) == (night, night)


def _meter_twin(together: bool) -> dict[str, Any]:
    from pyracast.metering.models import (
        EpiasCollectionJob,
        EpiasConnectionRevision,
        EpiasMeterEvidence,
        OfficialScheduleMapping,
    )
    from pyracast.metering.official_schedules import configure_official_schedule
    from pyracast.metering.operations import resolve_settlement_contradiction
    from pyracast.orchestration.onboarding import reconcile_production
    from pyracast.plants.measurements import select_measurements
    from pyracast.regions.models import Region
    from tests.support.meter_periods import Meter
    from tests.support.metering import run_admitted_epias_job
    from tests.support.official_schedule_jobs import UNIT, JobProvider
    from tests.support.trash_operations import remaining_purge_work
    from tests.support.workspace_isolation import archived_realtime, changed_market

    call_command("flush", verbosity=0, interactive=False)
    mail.outbox.clear()
    clock = Clock(CONNECTION_TIME - timedelta(minutes=5))
    market = Market(clock, scenario=changed_market, settlement_directory={})
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=httpx.MockTransport(market.respond)) as http,
    ):
        control_run(patch, clock)
        sample_meter_horizon(patch)
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        patch.setattr("pyracast.metering.client._cached_client", lambda: provider)
        held_weather(FIRST_DAY, MORNING.date() + timedelta(days=6))
        weather_calls = weather_attempts(patch, clock)
        _, operator = verified_admin()
        a = applicant("North", CODE, FIRST_DAY)
        drain(clock)
        a.confirm()
        a.approve(operator)
        a.schedule()
        assert reconcile_production()
        archived_realtime(a.plant, clock.now, 71)
        drain(clock)
        for instant in (MORNING, MORNING + timedelta(minutes=20), clock.now + timedelta(days=2)):
            clock.advance(instant - clock.now)
            drain(clock)
        _creation_step(100)
        if together:
            b = applicant("South", OTHER_CODE, clock.now.date() - timedelta(days=1))
            drain(clock)
            b.approve(operator)
            for meter in (
                Meter(82, 21, OTHER_CODE),
                Meter(83, 21, OTHER_CODE),
                Meter(83, None, OTHER_CODE),
            ):
                attach(patch, b.plant, operator, clock.now, meter)
            mapping = configure_official_schedule(
                b.plant.pk,
                actor=operator,
                starts_on=clock.now.date(),
                ends_before=None,
                units=(UNIT,),
                client=JobProvider(),
            )
        attach(patch, a.plant, operator, clock.now, Meter(72, 31))
        link = attach(patch, a.plant, operator, clock.now, Meter(72))
        from pyracast.epias import EpiasPlant
        from pyracast.metering.directory_models import DirectoryHead, DirectoryScope
        from pyracast.metering.market_directory import _publish, _validated

        def publish_realtime() -> None:
            rt_head, _ = DirectoryHead.objects.get_or_create(scope=DirectoryScope.REALTIME)
            _publish(
                rt_head,
                _validated(
                    DirectoryScope.REALTIME,
                    (
                        EpiasPlant(72, CODE, "Solar 72", "72"),
                        EpiasPlant(83, OTHER_CODE, "Solar 83", "83"),
                    ),
                    clock.now,
                ),
            )

        publish_realtime()
        archived_realtime(a.plant, clock.now, 72)
        drain(clock)
        clock.advance(timedelta(days=1, hours=17))
        publish_realtime()
        reconcile_directory_at(clock.now)
        for job in EpiasCollectionJob.objects.filter(
            connection=link, source_kind="settlement_injection", status="pending"
        ):
            assert run_admitted_epias_job(job.pk, now=clock.now)
        assert not weather_calls
        [batch] = [
            (owner, call)
            for owner, call in market.calls
            if call.at == clock.now and call.endpoint == "injection-quantity-powerplant-list"
        ]
        assert batch[0] is None
        assert batch[1].status == 200
        link.refresh_from_db()
        assert link.settlement_plant_id == 31
        assert any(
            item.identity == 31 for pk, item in market.calls if pk == a.plant.pk or pk is None
        )
        key = "meter_identity_contradictions"
        alarms = listed(check(key), Window(clock.now, DISPATCH_LAG))
        assert not alarms.filter(pk=a.plant.region_id).exists()
        if together:
            assert alarms.filter(pk=b.plant.region_id).exists()
            held = plant_code_state(b.plant)
            assert held.contradiction
            assert resolve_settlement_contradiction(
                b.plant.pk,
                access=Platform(operator),
                expected_version=held.version,
                contradiction_id=held.contradiction.evidence_id,
                provider_plant_id=83,
                settlement_plant_id=22,
            )
            reconcile_directory_at(clock.now)
            assert not alarms.exists()
            assert EpiasMeterEvidence.objects.filter(
                connection__plant=b.plant, resolves__isnull=False, settlement_plant_id=22
            ).exists()
            assert OfficialScheduleMapping.objects.filter(pk=mapping.pk, plant=b.plant).exists()
            b.bin()
            b.restore()
            b.bin()
            patch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 12)
            due = clock.now + timedelta(days=31)
            work = remaining_purge_work()
            assert purge_expired(due)["plants"] == 0
            while Region.objects.filter(pk=b.plant.region_id).exists():
                remaining = remaining_purge_work()
                assert remaining < work
                work = remaining
                purge_expired(due)
            assert not OfficialScheduleMapping.objects.filter(pk=mapping.pk).exists()
            assert not EpiasMeterEvidence.objects.filter(connection__plant_id=b.plant.pk).exists()
            assert not EpiasConnectionRevision.objects.filter(
                connection__plant_id=b.plant.pk
            ).exists()
        latest = EpiasConnectionRevision.objects.get(connection=link, revision=link.revision)
        assert latest.meter_period_start == 2
        canonical = comparison_for(a, operator)
        configuration = a.plant.current_configuration
        assert configuration
        rows, _ = select_measurements(
            configuration, clock.now - timedelta(days=45), clock.now, clock.now
        )
        assert rows
        return {
            "hours": [(row.starts_at, row.energy_mwh, row.source) for row in rows],
            "period": (latest.meter_period_start, latest.connected_at),
            "remaining": remaining_purge_work(),
            "evidence": list(
                EpiasMeterEvidence.objects.filter(connection=link)
                .order_by("pk")
                .values_list(
                    "entry_kind", "outcome", "settlement_plant_id", "effective_at", "known_at"
                )
            ),
            "code": a.code(),
            "alarms": list(alarms.values_list("pk", flat=True)),
            "responses": {
                path: canonical.response(body)
                for path, body in a.responses_for_day(MORNING.date() + timedelta(days=1)).items()
            },
            "xlsx": _comparison_workbook(a, canonical),
            "mail": _forecast_message(a, canonical),
        }


def test_settlement_changes_and_interrupted_purge_stay_in_their_workspace(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    alone = _meter_twin(False)
    together = _meter_twin(True)
    for key, expected in alone.items():
        assert together[key] == expected, key


def test_approval_and_confirmation_stay_isolated_across_neighbor_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    stable_workbook: None,
    solo_run: Callable[[], dict[str, Any]],
) -> None:
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    alone = solo_run()
    events = alone["records"]["regions.AuditEvent"]
    approved = next(row for row in events if row["action"] == "region_approved")
    assert "market_code" in approved["details"]
    evidence = approved["details"]["market_code"]
    assert evidence["proposal_state"] == "accepted"
    assert evidence["accepted_origin"] == "workspace"
    assert evidence["code"] == CODE
    assert evidence["proposal_id"] == alone["records"]["metering.PlantCodeProposal"][0]["id"]
    together = _twin("open")
    alone = _with_existing_feed(alone, first_pending=1)
    for key, value in alone.items():
        assert together[key] == value, key


@pytest.mark.parametrize("purge", ["before", "after", "never"])
def test_meter_history_and_training_stay_local_through_a_handover(
    monkeypatch: pytest.MonkeyPatch, purge: str
) -> None:
    from pyracast.accounts.models import Membership, WorkspaceRole
    from pyracast.irradiance import local_day_bounds
    from pyracast.metering.models import EpiasCollectionJob, EpiasConnectionRevision
    from pyracast.plants.measurements import (
        production_identity_current,
        select_production_measurements,
    )
    from pyracast.plants.models import CalibrationRun, ProductionObservation
    from pyracast.plants.preparation import prepare_calibration
    from pyracast.plants.production import production_history
    from pyracast.plants.production_changes import ObservationInput
    from pyracast.plants.training import run_calibration
    from tests.support.meter_periods import Meter, collected
    from tests.support.plant_operations import make_plant
    from tests.support.plant_training import actual_snapshot_for
    from tests.support.production_files import enter_observations, import_file
    from tests.support.settlement_calibration import settlement

    north, a = make_plant(monkeypatch, label="North")
    south, b = make_plant(monkeypatch, label="South")
    Membership.objects.create(user=north.member, tenant=south.tenant, role=WorkspaceRole.VIEWER)
    meter = Meter(settlement=77)
    linked = attach(monkeypatch, a, north.admin, NOW - timedelta(days=80), meter)
    done = EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="realtime_generation"
    ).latest("target_date")
    collected([done], NOW - timedelta(days=79))
    a.refresh_from_db()
    configuration = a.current_configuration
    days = [date(2026, 10, 1) + timedelta(days=i) for i in range(7)]
    for day in days:
        actual_snapshot_for(north, day)
        settlement(linked, configuration, day)
    settlement(linked, configuration, date(2026, 11, 8))
    start, end = local_day_bounds(days[0], configuration.timezone)
    values = [
        ObservationInput(
            start + timedelta(hours=i), start + timedelta(hours=i + 1), Decimal(str(float(i - 11)))
        )
        for i in (12, 13)
    ]
    enter_observations(
        Member(north.member),
        north.tenant.pk,
        a.region_id,
        a.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        observations=values,
    )

    def readings() -> dict[str, Any]:
        return production_history(a, start_date=days[0], end_date=days[0])

    def selection() -> Any:
        return select_production_measurements(a, a.current_configuration, start, end, NOW).selection

    original = readings()
    mask = selection()
    assert [row["effective"]["energy_mwh"] for row in original["intervals"][11:15]] == [
        26,
        1,
        2,
        26,
    ]
    assert len(mask.providers) == 24
    run = CalibrationRun.objects.filter(plant=a).first() or prepare_calibration(a.pk)
    assert run is not None
    assert run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.dataset_sha256
    trained = run.dataset_sha256, run.result
    client = Client()
    client.force_login(north.member)
    response = client.get(
        f"/api/tenants/{north.tenant.pk}/regions/{a.region_id}/plants/{a.pk}/production/",
        {"start_date": days[0].isoformat(), "end_date": days[0].isoformat()},
    )
    assert response.status_code == 200
    selected = response.json()["intervals"][12:14]
    release(monkeypatch, a, north.admin, NOW)
    foreign = attach(monkeypatch, b, south.admin, NOW, meter)
    assert not ProductionObservation.objects.filter(plant=b).exists()
    assert not foreign.epiassnapshot_set.exists()
    exported = [
        ObservationInput(
            datetime.fromisoformat(row["starts_at"]),
            datetime.fromisoformat(row["ends_at"]),
            Decimal(str(row["effective"]["energy_mwh"])),
        )
        for row in selected
    ]
    assert exported == [
        ObservationInput(value.starts_at, value.ends_at, Decimal(str(value.energy_mwh)))
        for value in mask.effective
        if value.pk is not None
    ]
    assert exported == values
    import_file(south, b, exported)
    assert list(
        ProductionObservation.objects.filter(plant=b)
        .order_by("starts_at")
        .values_list("energy_mwh", flat=True)
    ) == [1, 2]

    def remove_south() -> None:
        trash_region(Member(south.member), south.tenant.pk, b.region_id)
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1

    if purge == "before":
        remove_south()
    attach(monkeypatch, a, north.admin, NOW, meter)
    if purge == "after":
        remove_south()
    a.refresh_from_db()
    assert (
        EpiasConnectionRevision.objects.filter(
            connection=linked, meter_period_start=1, code_run_start=1
        ).count()
        == 2
    )
    assert selection() == mask
    assert readings() == original
    assert production_identity_current(run)
    run.refresh_from_db()
    assert (run.dataset_sha256, run.result) == trained
    assert prepare_calibration(a.pk) is None
    assert not EpiasCollectionJob.objects.filter(
        connection=linked,
        connection_revision=2,
        source_kind=done.source_kind,
        target_date=done.target_date,
        status="pending",
    ).exists()


@pytest.mark.parametrize("hour", [0, 12])
def test_reconnecting_during_another_plants_service_keeps_the_detector(
    monkeypatch: pytest.MonkeyPatch, hour: int
) -> None:
    from pyracast.incidents.detection_state import OutageDetectionScan
    from pyracast.method_forecasts.outage_runtime import _claim
    from tests.support.outage_scan import (
        STOP_AT_END,
        STOP_AT_START,
        history_limit,
        local_midnight,
        new_scan,
        outcome,
        scan_days,
        scan_through,
    )
    from tests.support.plant_capacity import FIRST, SECOND, make_capacity_site
    from tests.support.plant_capacity import MORNING as SCAN_TIME
    from tests.support.plant_operations import make_plant

    south, b = make_plant(monkeypatch, label="south")
    site = make_capacity_site(monkeypatch, [FIRST, SECOND], label="north")
    plant, admin = site.plant, site.system.admin
    day = timedelta(days=1)
    attach(monkeypatch, plant, admin, SCAN_TIME - 20 * day)
    stop = SCAN_TIME.date() - 6 * day
    scan_days(monkeypatch, {stop: STOP_AT_END, stop + day: STOP_AT_START})
    scan = new_scan(site)
    scan_through(scan, stop)
    kept = outcome(site)
    assert kept.candidates
    floor = history_limit(site)
    steps = waiting_steps(SCAN_TIME).get(plant.region_id, ())
    release(monkeypatch, plant, admin, SCAN_TIME - 5 * day)
    attach(monkeypatch, b, south.admin, SCAN_TIME - 5 * day)
    at = local_midnight(plant, stop + 2 * day) + timedelta(hours=hour)
    attach(monkeypatch, plant, admin, at)
    assert history_limit(site) == floor
    assert outcome(site) == kept
    assert waiting_steps(SCAN_TIME).get(plant.region_id, ()) == steps
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=SCAN_TIME)
    claim = _claim(scan.pk, SCAN_TIME)
    assert claim
    assert claim.start_day == stop + day
    assert claim.state == kept.detector


def test_two_workspaces_share_catalogues_unit_editions_and_isolate_failures_and_purges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.epias import kgup_day_bounds
    from pyracast.metering.official_schedule_status import latest_schedule_archive
    from pyracast.metering.official_schedules import official_schedule_hours

    first, left = make_plant(monkeypatch, label="first")
    second, right = make_plant(monkeypatch, label="second")
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    current_now = NOW
    monkeypatch.setattr("django.utils.timezone.now", lambda: current_now)
    a, b = manual_mapping(first, left), manual_mapping(second, right)
    enqueue_official_schedule_jobs(NOW)
    for index, mapping in enumerate((a, b)):
        job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
        current_now = NOW + timedelta(minutes=index)
        assert run_official_schedule_job(job.pk, now=current_now)
    assert provider.requests == [TODAY]
    assert len(provider.calls) == 3
    saved = OfficialScheduleSnapshot.objects.get(mapping=a)
    copied = OfficialScheduleSnapshot.objects.get(mapping=b)
    assert copied.retrieved_at == NOW
    assert b.receipts.get().knowledge.available_at == NOW + timedelta(minutes=1)
    bounds = kgup_day_bounds(TODAY)
    assert official_schedule_hours(right, *bounds, known_by=NOW) == []
    assert len(official_schedule_hours(right, *bounds, known_by=NOW + timedelta(minutes=1))) == 24
    archive = latest_schedule_archive(right)
    assert archive is not None
    assert archive.saved_at == NOW + timedelta(minutes=1)
    trash_region(Member(second.member), second.tenant.pk, second.region.pk)
    assert purge_expired(current_now + RETENTION)["plants"] == 1
    assert OfficialScheduleSnapshot.objects.get().pk == saved.pk
    trash_region(Member(first.member), first.tenant.pk, first.region.pk)
    assert purge_expired(current_now + RETENTION)["plants"] == 1
    assert not OfficialScheduleSnapshot.objects.exists()


@pytest.mark.parametrize("missing", [841, 999])
def test_an_unpublished_unit_does_not_discard_a_neighbors_complete_plan(
    monkeypatch: pytest.MonkeyPatch, missing: int
) -> None:
    from pyracast.metering.models import OfficialEdition, OfficialResource, OfficialSubscription
    from pyracast.metering.official_schedules import (
        configure_official_schedule,
        revoke_official_schedule,
    )
    from tests.support.official_schedule_jobs import MOVED_UNIT, UNIT

    first, left = make_plant(monkeypatch, label="West", eic=CODE)
    second, right = make_plant(monkeypatch, label="East", eic=OTHER_CODE)
    market = Market(Clock(NOW), missing_unit=missing)
    other = MOVED_UNIT if missing == 841 else UNIT
    with httpx.Client(transport=httpx.MockTransport(market.schedule_response)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(
            "pyracast.metering.official_schedules.get_epias_client", lambda: provider
        )
        a = configure_official_schedule(
            left.pk, actor=first.admin, starts_on=TODAY, ends_before=None, units=(UNIT, MOVED_UNIT)
        )
        b = configure_official_schedule(
            right.pk, actor=second.admin, starts_on=TODAY, ends_before=None, units=(other,)
        )
        enqueue_official_schedule_jobs(NOW)
        job = OfficialScheduleJob.objects.get(mapping=a)
        assert not run_official_schedule_job(job.pk, now=NOW)
        shared = OfficialEdition.objects.get(product="plan")
        assert shared.uevcb_eic == other.uevcb_eic
        assert run_official_schedule_job(OfficialScheduleJob.objects.get(mapping=b).pk, now=NOW)
        saved = OfficialScheduleSnapshot.objects.get(mapping=b)
        assert saved.receipts.get().inputs.get().edition_id == shared.pk
        market.missing_unit = None
        job.refresh_from_db()
        assert run_official_schedule_job(job.pk, now=job.available_at)
        job.refresh_from_db()
        assert (job.status, job.last_error) == ("succeeded", "")
        withheld = a.receipts.get()
        assert (withheld.completeness, withheld.outcome, withheld.proof_kind) == (
            "complete",
            "withheld",
            "unproven",
        )
        assert withheld.inputs.count() == 2
        assert not OfficialScheduleSnapshot.objects.filter(mapping=a).exists()
        assert [u for _, _, _, u, _ in market.schedule_calls if u] == [841, 999, missing]
        assert len([c for c in market.schedule_calls if c[0] == "uevcb-list"]) == 1
        assert OfficialEdition.objects.filter(product="plan").count() == 2
        assert revoke_official_schedule(a.pk, actor=first.admin)
        assert OfficialScheduleSnapshot.objects.get().pk == saved.pk
        assert OfficialSubscription.objects.filter(active=True).get().mapping_id == b.pk
    before = list(OfficialEdition.objects.order_by("pk").values())
    for site in (second, first):
        trash_region(Member(site.member), site.tenant.pk, site.region.pk)
        assert purge_expired(NOW + RETENTION)["plants"] == 1
        assert list(OfficialEdition.objects.order_by("pk").values()) == before
    assert not OfficialSubscription.objects.exists()
    assert OfficialResource.objects.filter(state="active").count() == 2


def test_capacity_refusal_is_private_and_a_larger_neighbor_uses_the_same_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.metering.models import OfficialEdition
    from pyracast.orchestration.delivery_health import delivery_health
    from tests.support.plant_operations import add_capacity_row

    first, left = make_plant(monkeypatch, label="Smaller")
    second, right = make_plant(monkeypatch, label="Larger")

    def expand() -> dict[str, object]:
        return {"first_day": TODAY.isoformat(), "export_limit_mw": 200, "dc_capacity_mw": 260}

    assert add_capacity_row(second, right, **expand()).status_code == 200
    provider = JobProvider()
    provider.result = Decimal(1500)
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    a, b = manual_mapping(first, left), manual_mapping(second, right)
    enqueue_official_schedule_jobs(NOW)
    for mapping, expected in ((a, False), (b, True)):
        job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
        assert run_official_schedule_job(job.pk, now=NOW) is expected
    assert provider.requests == [TODAY]
    assert OfficialScheduleSnapshot.objects.get().mapping_id == b.pk
    edition = OfficialEdition.objects.get(product="plan")
    assert delivery_health(NOW).counts["official_schedule_capacity_refused"] == 1
    assert add_capacity_row(first, left, **expand()).status_code == 200
    assert delivery_health(NOW).counts["official_schedule_capacity_refused"] == 0
    assert OfficialEdition.objects.get(product="plan").pk == edition.pk
