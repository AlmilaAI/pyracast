import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import DataError, IntegrityError, connection, connections, transaction
from django.test import Client
from django.utils import timezone
from rest_framework.pagination import PageNumberPagination

from pyracast.accounts import support
from pyracast.accounts.models import SupportClosing, Tenant
from pyracast.api import permissions
from pyracast.api.permissions import PLANT, ROUTE_POLICIES, TENANT
from tests.support.api import verified_admin
from tests.support.domain import make_system
from tests.support.support_visits import (
    open_path,
    operator_in_visit,
    operator_session,
    reads,
    support_headers,
    visits,
)
from tests.support.workspace_screens import ADDRESS, LOCATION_NOTE, OUTAGE_TITLE, workspace_screens

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_visit_and_read_records_have_tables() -> None:
    assert {"accounts_supportvisit", "accounts_supportread"} <= set(
        connection.introspection.table_names()
    )


def test_each_accessed_screen_is_recorded_once_without_customer_values(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    headers = support_headers(client, visit)
    paths = screens.paths()
    names = (
        "production",
        "source",
        "outages",
        "candidates",
        "location",
        "email",
        "pending",
        "history",
        "proposal",
        "members",
        "invitations",
        "trash",
    )
    for name in names:
        assert client.head(paths[name], headers=headers).status_code == 200, name
    assert not reads().objects.filter(visit=visit).exists()
    for _ in range(2):
        for name in names:
            assert client.get(paths[name], headers=headers).status_code == 200, name
    monkeypatch.setattr(PageNumberPagination, "page_size", 1)
    first = client.get(paths["sites"], headers=headers)
    assert first.status_code == 200
    next_page = first.json()["next"]
    assert next_page is not None
    assert client.get(next_page, headers=headers).status_code == 200
    site = screens.plant.region_id
    expected = {
        ("regions/plants/production", site),
        ("regions/plants/production-source", site),
        ("regions/plants/outages", site),
        ("regions/plants/outage-candidates", site),
        ("regions/location-change-requests", site),
        ("regions/reminders", site),
        ("change-requests", None),
        ("members", None),
        ("invitations", None),
        ("trash/regions", None),
        ("sites", None),
    }
    actual = list(reads().objects.filter(visit=visit).values_list("resource", "site_id"))
    assert len(actual) == len(expected)
    assert set(actual) == expected
    logs = [
        record.message for record in pyracast_logs.records if '"support_read"' in record.message
    ]
    assert len(logs) == len(expected)
    assert all(
        not any(value in line for value in (ADDRESS, LOCATION_NOTE, OUTAGE_TITLE)) for line in logs
    )
    payloads = [json.loads(line) for line in logs]
    assert {(line["view"], line.get("site_id")) for line in payloads} == expected


def test_a_visit_record_names_a_resource_of_at_most_100_characters() -> None:
    _, visit = operator_in_visit(make_system().tenant)
    row = reads().objects.create(
        visit=visit, resource="regions/reminders", read_at=visit.started_at
    )
    assert row.resource == "regions/reminders"
    with pytest.raises(DataError), transaction.atomic():
        reads().objects.create(visit=visit, resource="r" * 101, read_at=visit.started_at)


def test_a_visit_can_only_be_updated_to_close_it_once() -> None:
    _, visit = operator_in_visit(make_system().tenant)
    rows = visits().objects.filter(pk=visit.pk)
    with pytest.raises(IntegrityError), transaction.atomic():
        rows.update(reason="Rewritten")
    assert rows.update(closed_at=visit.started_at, closing="left") == 1
    for changes in ({"closing": "replaced"}, {"reason": "Rewritten"}, {"closed_at": None}):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.update(**changes)


def test_a_late_leave_keeps_the_replacement_closing_and_its_audit_line(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="First workspace")
    client, stale_visit = operator_in_visit(tenant)
    other = Tenant.objects.create(name="Second workspace")
    assert client.post(open_path(other), {"reason": "Second"}).status_code == 303
    first_closing = visits().objects.get(pk=stale_visit.pk)
    assert first_closing.closed_at is not None
    assert first_closing.closing == SupportClosing.REPLACED
    assert stale_visit.closed_at is None

    support.close(stale_visit, SupportClosing.LEFT)

    persisted = visits().objects.get(pk=stale_visit.pk)
    assert (persisted.closed_at, persisted.closing) == (
        first_closing.closed_at,
        first_closing.closing,
    )
    lines = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"support_closed"' in record.message
    ]
    assert [(line["target_id"], line["reason"]) for line in lines] == [
        (stale_visit.pk, SupportClosing.REPLACED)
    ]


def test_the_console_filters_visits_and_shows_their_end_and_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    client, visit = operator_in_visit(system.tenant)
    for resource, site_id in (("sites", None), ("regions/plants/forecast", system.region.pk)):
        reads().objects.create(
            visit=visit, resource=resource, site_id=site_id, read_at=visit.started_at
        )
    path = "/admin/accounts/supportvisit/"
    active = client.get(path)
    assert active.status_code == 200
    assert list(active.context["cl"].result_list) == [visit]
    assert b">Open<" in active.content

    other = Tenant.objects.create(name="Second workspace")
    assert client.post(open_path(other), {"reason": "Second"}).status_code == 303
    current = visits().objects.get(tenant_id=other.pk)
    monkeypatch.setattr(timezone, "now", lambda: current.ends_at)
    listing = client.get(path)
    assert listing.status_code == 200
    assert set(listing.context["cl"].result_list) == {visit, current}
    assert " · Replaced".encode() in listing.content
    assert " · Expired".encode() in listing.content

    filtered = client.get(path, {"tenant_id": visit.tenant_id})
    assert filtered.status_code == 200
    assert list(filtered.context["cl"].result_list) == [visit]
    for value in ("abc", "9223372036854775808"):
        rejected = client.get(path, {"tenant_id": value})
        assert rejected.status_code == 200
        assert list(rejected.context["cl"].result_list) == []

    detail = client.get(f"{path}{visit.pk}/change/")
    assert detail.status_code == 200
    assert "Plants · ".encode() in detail.content
    assert f"Forecast · {system.region.pk} · ".encode() in detail.content


@pytest.mark.parametrize(("age", "removable"), [(364, False), (366, True)])
def test_a_visit_and_its_reads_are_retained_for_365_days(age: int, removable: bool) -> None:
    _, operator = verified_admin()
    tenant = make_system().tenant
    started = timezone.now() - timedelta(days=age)
    visit = visits().objects.create(
        user=operator,
        tenant_id=tenant.pk,
        workspace=tenant.name,
        reason="Historic",
        session_digest="a" * 64,
        started_at=started,
        ends_at=started + timedelta(minutes=30),
    )
    read = reads().objects.create(visit=visit, resource="sites", read_at=started)
    with pytest.raises(IntegrityError), transaction.atomic():
        reads().objects.filter(pk=read.pk).update(read_at=timezone.now())
    if removable:
        assert read.delete()[0] == 1
        assert visit.delete()[0] == 1
    else:
        with pytest.raises(IntegrityError), transaction.atomic():
            read.delete()
        with pytest.raises(IntegrityError), transaction.atomic():
            visits().objects.filter(pk=visit.pk)._raw_delete("default")


@pytest.mark.parametrize("previous_visit", [False, True])
def test_opening_from_two_synchronized_sessions_keeps_one_visit(previous_visit: bool) -> None:
    tenant = make_system().tenant
    other = Tenant.objects.create(name="Another workspace")
    first, operator = verified_admin()
    second = operator_session(operator)
    if previous_visit:
        assert first.post(open_path(tenant), {"reason": "First"}).status_code == 303
        existing = visits().objects.get(user=operator)
        leave_headers = support_headers(first, existing)
    rendezvous = Barrier(2, timeout=10)

    def submit(client: Client, workspace: Tenant, leave: bool) -> int:
        try:
            rendezvous.wait()
            if leave:
                return client.post(
                    "/api/session/support/end/",
                    {},
                    content_type="application/json",
                    headers=leave_headers,
                ).status_code
            return client.post(open_path(workspace), {"reason": "Look"}).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(submit, first, tenant, previous_visit)
        b = pool.submit(submit, second, other, False)
        assert a.result(timeout=20) == (204 if previous_visit else 303)
        assert b.result(timeout=20) == 303

    assert visits().objects.filter(closed_at__isnull=True).count() == 1
    closed = visits().objects.get(closed_at__isnull=False)
    if previous_visit:
        assert closed.tenant_id == tenant.pk
        assert closed.closing in {"left", "replaced"}
        assert visits().objects.get(closed_at__isnull=True).tenant_id == other.pk
    else:
        assert closed.closing == "replaced"


def test_a_read_is_named_by_its_route_without_ids() -> None:
    names = {route: permissions.resource_of(route) for route in ROUTE_POLICIES}
    assert [
        route
        for route, name in names.items()
        if "<" in name or "api/tenants" in name or name.endswith("/") or len(name) > 100
    ] == []
    assert names[PLANT + "forecast/"] == "regions/plants/forecast"
    assert names[TENANT + "change-requests/<int:request_id>/approve/"] == "change-requests/approve"
    assert names[TENANT + "trash/regions/"] == "trash/regions"


def test_the_first_read_of_each_resource_and_site_is_recorded_once(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    headers = support_headers(client, visit)
    forecast = screens.paths()["forecast"]
    export = screens.plant_path + "performance/export/"
    region = screens.plant.region_id
    assert client.head(forecast, headers=headers).status_code == 200
    assert client.head(export, headers=headers).status_code == 200
    assert not reads().objects.exists()
    for _ in range(2):
        assert client.get(forecast, headers=headers).status_code == 200
    assert client.get(export, headers=headers).status_code == 200
    expected = [
        ("regions/plants/forecast", region),
        ("regions/plants/performance/export", region),
    ]
    assert list(reads().objects.order_by("pk").values_list("resource", "site_id")) == expected
    lines = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"support_read"' in record.message
    ]
    assert [(line["view"], line["site_id"]) for line in lines] == expected
# Run once beside this change.
