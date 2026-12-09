import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import pytest
from django.core.cache import caches
from django.urls import get_resolver
from django.urls.resolvers import RoutePattern
from openpyxl import load_workbook
from rest_framework import serializers

from pyracast.api.permissions import ROUTE_POLICIES, Access, Policy
from pyracast.plants.comparison_workbook import XLSX_MIME
from tests.support.openapi import components, document
from tests.support.route_requests import concrete, walk_routes
from tests.support.workspace_isolation import (
    ACTORS,
    CASES,
    NOT_REFERENCES,
    SUPPORT_READS,
    Actor,
    Call,
    Form,
    Outcome,
    RowChanges,
    Values,
    WorkspacePair,
    build_pair,
    database_fingerprint,
    row_changes,
    rows_as_json,
    support_read_sites,
)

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


def _workbook(response: _MonkeyPatchedWSGIResponse) -> object:
    sheets = load_workbook(BytesIO(response.content), read_only=True)
    cells = [
        [str(cell) for row in sheet.iter_rows(values_only=True) for cell in row if cell is not None]
        for sheet in sheets.worksheets
    ]
    return {
        "type": response["Content-Type"],
        "file": response["Content-Disposition"],
        "cells": cells,
    }


def _answer(response: _MonkeyPatchedWSGIResponse) -> Answer:
    if response.get("Content-Type", "").startswith(XLSX_MIME):
        return response.status_code, _workbook(response)
    if not response.content:
        return response.status_code, None
    return response.status_code, response.json()


def _names_an_id(key: str) -> bool:
    return key in ("id", "ids") or key.endswith(("_id", "_ids"))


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


def _send(
    pair: WorkspacePair, actor: Actor, route: str, method: str, form: Form, values: Values
) -> Sent:
    call = form.build(pair, values)
    path = concrete(
        route,
        {
            name.removeprefix("path:"): value
            for name, value in values.items()
            if name.startswith("path:")
        },
    )
    if call.query:
        path += "?" + urlencode(call.query)
    caches["throttle"].clear()
    before = database_fingerprint()
    response = pair.clients[actor].generic(
        method,
        path,
        b"" if call.body is None else json.dumps(call.body).encode(),
        content_type=call.content_type,
        headers=pair.headers(actor),
    )
    changes = row_changes(before, database_fingerprint()).without(SUPPORT_READS)
    assert support_read_sites() <= pair.b.region_ids(), (route, method, actor)
    answer = _answer(response)
    _assert_nothing_of_a(pair, answer[1], (route, method, form.name, actor))
    return Sent(answer, changes)


def _refusal(policy: Policy, actor: Actor) -> Outcome | None:
    if policy.access == Access.ADMIN and actor == "viewer":
        return Outcome(403, "workspace_admin_required")
    if policy.access == Access.PERSONAL and actor == "visit":
        return Outcome(403, "permission_denied")
    return None


def _assert_outcome(pair: WorkspacePair, answer: Answer, outcome: Outcome, where: object) -> None:
    status, body = answer
    code = body.get("code") if isinstance(body, dict) and status >= 400 else None
    assert (status, code) == (outcome.status, outcome.code), (where, body)
    if outcome.shows is not None and outcome.of is not None:
        assert outcome.shows(body) == outcome.of(pair.b), (where, body)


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


def _at(node: object, parts: list[str]) -> Iterator[object]:
    if not parts:
        yield node
    elif parts[0] == "*" and isinstance(node, list):
        for item in node:
            yield from _at(item, parts[1:])
    elif isinstance(node, dict) and parts[0] in node:
        yield from _at(node[parts[0]], parts[1:])


def _carried(call: Call, slot: str, value: int) -> bool:
    place, _, name = slot.partition(":")
    if place == "path":
        return True
    if place == "query":
        return call.query.get(name) == str(value)
    return value in _at(call.body, name.removeprefix("/").split("/"))


def _sent_with_slots(
    pair: WorkspacePair, actor: Actor, route: str, method: str, form: Form, values: Values
) -> Sent:
    call = form.build(pair, values)
    missing = [slot for slot, value in values.items() if not _carried(call, slot, value)]
    assert missing == [], (route, method, form.name, missing)
    return _send(pair, actor, route, method, form, values)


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
        f"{parameter['in']}:{parameter['name']}": parameter["schema"]
        for parameter in operation.get("parameters", ())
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


def _inputs_read(monkeypatch: pytest.MonkeyPatch) -> list[serializers.BaseSerializer[Any]]:
    """Every serializer a view builds from request input, as it builds it."""
    constructed: list[serializers.BaseSerializer[Any]] = []
    original = serializers.BaseSerializer.__init__

    def record(self: serializers.BaseSerializer[Any], *args: Any, **kwargs: Any) -> None:
        if "data" in kwargs:
            constructed.append(self)
        original(self, *args, **kwargs)

    monkeypatch.setattr(serializers.BaseSerializer, "__init__", record)
    return constructed


def _field_pointers(field: serializers.Field[Any, Any, Any, Any], at: str) -> Iterator[str]:
    if isinstance(field, serializers.ListSerializer | serializers.ListField):
        assert field.child is not None
        yield from _field_pointers(field.child, at + "/*")
    elif isinstance(field, serializers.Serializer):
        for name, child in field.fields.items():
            if not child.read_only:
                yield from _field_pointers(child, f"{at}/{name}")
    else:
        yield at


def _read_inputs(constructed: list[serializers.BaseSerializer[Any]], method: str) -> set[str]:
    place = "query:" if method == "GET" else "body:"
    pointers = {
        pointer for serializer in constructed for pointer in _field_pointers(serializer, "")
    }
    if place == "query:":
        return {place + pointer.removeprefix("/") for pointer in pointers}
    return {place + pointer for pointer in pointers}


def _another_workspace_is_absent(
    pair: WorkspacePair, route: str, method: str, form: Form, actor: Actor
) -> dict[str, Sent]:
    """Every variant answers as if A's references named nothing; returns the absent answers."""
    policy = ROUTE_POLICIES[route][method]
    absent_answers: dict[str, Sent] = {}
    for variant, foreign in _variants(form):
        where = (route, method, form.name, actor, variant)
        outcome = (
            FOREIGN_WORKSPACE[actor]
            if TENANT_SLOT in foreign
            else _refusal(policy, actor) or form.refused(foreign)[actor]
        )
        of_a = _sent_with_slots(pair, actor, route, method, form, _values(pair, form, foreign))
        absent = _sent_with_slots(
            pair, actor, route, method, form, _values(pair, form, foreign, absent=True)
        )
        assert of_a.answer == absent.answer, where
        _assert_outcome(pair, absent.answer, outcome, where)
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
    route: str, method: str, pair: WorkspacePair, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = CASES[route, method]
    policy = ROUTE_POLICIES[route][method]
    control = _control(policy)
    absent_answers = {
        (form.name, actor): _another_workspace_is_absent(pair, route, method, form, actor)
        for form in case.forms
        for actor in ACTORS
    }
    constructed = _inputs_read(monkeypatch)
    declared = set(operation_inputs(route, method))
    reads = method == "GET" or not any(form.slots for form in case.forms)
    for form in case.forms:
        for actor in ACTORS if reads else (control,):
            where = (route, method, form.name, actor, "positive")
            constructed.clear()
            positive = _sent_with_slots(pair, actor, route, method, form, _values(pair, form))
            _assert_outcome(
                pair, positive.answer, _refusal(policy, actor) or form.positive[actor], where
            )
            _assert_no_row_of_a(pair, positive.changes, where)
            if actor != control:
                continue
            assert _read_inputs(constructed, method) <= declared, where
            for slot in form.slots.keys() - {TENANT_SLOT}:
                absent = absent_answers[form.name, actor][slot]
                assert absent.answer != positive.answer or positive.changes, (where, slot)
