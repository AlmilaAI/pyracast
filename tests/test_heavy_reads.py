import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from typing import Any

import pytest
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import connection, connections
from django.test import Client

from pyracast.accounts import session_lock
from pyracast.accounts.models import Membership
from pyracast.plants import api as plants_api
from tests.support.auth_lifecycle import AUTH
from tests.support.plant_api import setup_plant

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
DAYS = {"start_date": "2026-01-01", "end_date": "2026-01-02"}
HEAVY_READS = [
    pytest.param("export/", {}, "plant_export_data", id="plant file"),
    pytest.param("days/", {}, "plant_days", id="days"),
    pytest.param("performance/", DAYS, "plant_production_comparison", id="comparison"),
    pytest.param("performance/export/", DAYS, "plant_production_comparison", id="comparison file"),
    pytest.param("error-cost/", {"month": "2026-01"}, "plant_month_error_cost", id="error cost"),
    pytest.param(
        "error-cost/export/",
        {"month": "2026-01"},
        "plant_month_error_cost",
        id="error cost file",
    ),
]


def same_browser(client: Client) -> Client:
    other = Client(raise_request_exception=False)
    name = settings.SESSION_COOKIE_NAME
    other.cookies[name] = client.cookies[name].value
    return other


@contextmanager
def held_in(
    monkeypatch: pytest.MonkeyPatch, step: str, read: Callable[[], Any]
) -> Iterator[Future[Any]]:
    """The block runs while the read stands in `step`; the read ends after the block."""
    reached, resume = Event(), Event()
    original = getattr(plants_api, step)

    def hold(*args: Any, **kwargs: Any) -> Any:
        reached.set()
        assert resume.wait(timeout=20)
        return original(*args, **kwargs)

    def run() -> Any:
        try:
            return read()
        finally:
            connections.close_all()

    monkeypatch.setattr(plants_api, step, hold)
    monkeypatch.setattr(session_lock, "_LOCK_TIMEOUT", "300ms")
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(run)
        try:
            assert reached.wait(timeout=10), reading.result(timeout=0)
            yield reading
        finally:
            resume.set()
        reading.result(timeout=20)


@pytest.mark.parametrize(("path", "query", "step"), HEAVY_READS)
def test_the_session_serves_and_stores_other_requests_during_a_heavy_read(
    path: str, query: dict[str, str], step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, base, plant = setup_plant()
    session = client.session
    # The heavy read itself is due to stamp the session's activity.
    session["last_activity_at"] = idle_since = time.time() - 120
    session.save()
    browser = same_browser(client)
    url = f"{base}{plant['id']}/{path}"

    with held_in(monkeypatch, step, lambda: browser.get(url, query)) as reading:
        assert client.session["last_activity_at"] > idle_since
        assert same_browser(client).get("/api/tenants/").status_code == 200
        meanwhile = client.session
        meanwhile["written_meanwhile"] = True
        meanwhile.save()

    assert reading.result().status_code == 200
    assert client.session["written_meanwhile"] is True


def test_a_heavy_read_cannot_bring_back_a_session_that_signed_out_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant = setup_plant()
    session = client.session
    session["last_activity_at"] = time.time() - 120
    session.save()
    browser = same_browser(client)
    url = f"{base}{plant['id']}/days/"

    with held_in(monkeypatch, "plant_days", lambda: browser.get(url)) as reading:
        signed_out = same_browser(client).delete(AUTH + "auth/session")
        assert signed_out.status_code == 401
        assert same_browser(client).get(url).status_code == 401

    assert settings.SESSION_COOKIE_NAME not in reading.result().cookies
    assert not Session.objects.filter(session_key=session.session_key).exists()
    assert same_browser(client).get(url).status_code == 401


def test_a_heavy_read_brings_the_session_key_it_renewed(settings: Any) -> None:
    client, base, plant = setup_plant()
    browser = same_browser(client)
    signed_in_with = browser.cookies[settings.SESSION_COOKIE_NAME].value
    # Django renews the session of a sign-in made under the previous application key.
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-application-key-for-this-test"  # noqa: S105

    assert browser.get(f"{base}{plant['id']}/days/").status_code == 200
    assert browser.cookies[settings.SESSION_COOKIE_NAME].value != signed_in_with
    assert browser.get("/api/tenants/").status_code == 200


def test_a_person_removed_during_a_heavy_read_gets_neither_its_answer_nor_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant = setup_plant()
    browser = same_browser(client)
    url = f"{base}{plant['id']}/days/"

    with held_in(monkeypatch, "plant_days", lambda: browser.get(url)) as reading:
        Membership.objects.all().delete()

    assert reading.result().status_code == 403
    assert same_browser(client).get(url).status_code == 403


def test_a_heavy_read_that_fails_leaves_the_session_free_and_its_connection_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, base, plant = setup_plant()
    browser = same_browser(client)
    url = f"{base}{plant['id']}/export/"

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("The workbook could not be written.")

    with monkeypatch.context() as broken:
        broken.setattr(plants_api, "write_plant_export_workbook", fail)
        assert browser.get(url).status_code == 500

    assert not connection.in_atomic_block
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        assert cursor.fetchone() == (0,)
    assert browser.get(url).status_code == 200
