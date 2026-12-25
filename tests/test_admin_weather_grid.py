import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, UserLanguagePreference
from pyracast.accounts.sessions import idle_seconds
from pyracast.hosted_weather.models import WeatherGridChange, WeatherGridDisposition
from pyracast.hosted_weather.plan import DAY
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts import grid_cells
from pyracast.method_forecasts.grid_cells import (
    GridChangeSummary,
    get_grid_change_detail,
    grid_review_summary,
    list_grid_changes,
)
from pyracast.openmeteo.series import HourWindow
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import expired_admin, verified_admin
from tests.support.budgets import assert_scale_invariant
from tests.support.concurrency import behind_held_statement, paused_in
from tests.support.delivery_health import answering_broker
from tests.support.domain import make_system
from tests.support.method_issues import neutral_plant
from tests.support.support_visits import operator_in_visit
from tests.support.trash_operations import sibling_plant
from tests.support.weather_acquisitions import (
    AT,
    FIXED,
    LATER,
    POINT,
    START,
    grid_change,
    grid_run,
    series,
)
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True, databases="__all__")
INDEX = "/admin/weather-grid/"


def _post(change: WeatherGridChange) -> dict[str, str]:
    return {
        "expected_before_run_id": str(change.before_id),
        "expected_after_run_id": str(change.after_id),
        "reason": "history_checked",
    }


def test_console_counts_zero_and_multiple_plants_stopped_feed_unpublished_and_bounded_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answering_broker(monkeypatch)
    client, _ = verified_admin()
    assert "No open weather grid changes." in client.get(INDEX).content.decode()
    change = grid_change()
    detail = f"{INDEX}{change.pk}/"
    assert grid_review_summary() == GridChangeSummary(1, 1, 0, 0)
    assert delivery_health(AT).counts["weather_grid_cell_changed"] == 1
    assert client.get(detail).context["detail"].matching_plant_count == 0
    for url in ("/admin/", "/admin/operations/"):
        assert f'href="{INDEX}"' in client.get(url).content.decode()
    system, plant = neutral_plant(monkeypatch)
    second = sibling_plant(system)
    Region.objects.filter(pk=second.region_id).update(latitude=39.001, longitude=35)
    weather_feed(plant, "stopped", calls=3, failures=6, stop_reason="provider_unavailable")
    assert grid_review_summary() == GridChangeSummary(1, 1, 0, 0)
    page = client.get(detail)
    assert page.context["detail"].matching_plant_count == 2
    for pk in (plant.region_id, second.region_id):
        assert f'href="/admin/plants/{pk}/"' in page.content.decode()
    assert client.post(detail, _post(change)).status_code == 302
    grid_run(START + 2 * DAY + timedelta(hours=6), fetched_at=LATER)
    for pk in (plant.region_id, second.region_id):
        trash_region(Member(system.member), system.tenant.pk, pk)
    assert purge_expired(timezone.now() + RETENTION + DAY) == {"regions": 2, "plants": 2}
    assert grid_review_summary() == GridChangeSummary(1, 1, 1, 1)
    assert delivery_health(LATER).counts["weather_grid_cell_changed"] == 1
    assert client.get(detail).context["detail"].matching_plant_count == 0
    assert b"history_checked" not in client.get(detail).content
    assert client.get(INDEX, {"status": "reviewed"}).context["page"].items[0].id == change.pk


def test_both_review_pages_scale_with_page_size_only(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = neutral_plant(monkeypatch)
    client, _ = verified_admin()
    grid_run(START, fetched_at=AT)

    def seed(count: int) -> None:
        for _ in range(count):
            index = WeatherGridChange.objects.count() + 1
            grid_run(START + index * DAY, fetched_at=AT + index * DAY, elevation_m=1000 + index)
            if index > 1:
                sibling = sibling_plant(system)
                Region.objects.filter(pk=sibling.region_id).update(
                    latitude=39 + index / 10000, longitude=35
                )

    def pages() -> None:
        index = client.get(
            INDEX, {"status": "all", "model": "icon_global", "kind": "single_run", "mode": "paid"}
        )
        assert index.status_code == 200
        page = index.context["page"]
        detail = client.get(f"{INDEX}{page.items[0].id}/")
        assert detail.status_code == 200
        assert page.count == detail.context["detail"].matching_plant_count

    assert_scale_invariant(seed, pages, small=2, large=20)
    assert list_grid_changes(page=2, page_size=10).items[0].after.elevation_m == 1010
    record = get_grid_change_detail(
        WeatherGridChange.objects.latest("pk").pk, plants_page=2, plants_page_size=12
    )
    assert record
    assert len(record.plants.items) == 8
    assert client.get(INDEX, {"mode": "free"}).context["page"].count == 0


@pytest.mark.parametrize(
    ("language", "pending", "reviewed"),
    [
        ("en", "Pending publication", "Series history checked; continuing"),
        ("tr", "Yay\u0131n bekleniyor", "Seri geçmişi incelendi; devam ediliyor"),
    ],
)
def test_unpublished_evidence_and_disposition_are_bilingual(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    pending: str,
    reviewed: str,
) -> None:
    monkeypatch.setattr(
        "pyracast.hosted_weather.store.publish_availability", lambda *args, **kwargs: False
    )
    client, operator = verified_admin()
    UserLanguagePreference.objects.create(user=operator, language=language)
    change = grid_change()
    url = f"{INDEX}{change.pk}/"
    page = client.get(url).content.decode()
    assert pending in page
    for evidence in (change.before, change.after):
        assert evidence.provenance_sha256 in page
        assert evidence.contract_sha256 in page
        assert "requested_variables" not in page
        assert "call_weight" not in page
    assert client.post(url, _post(change)).status_code == 302
    page = client.get(url).content.decode()
    assert operator.username in page
    assert reviewed in page
    assert 'name="reason"' not in page


@pytest.mark.parametrize(("language", "label"), [("en", "First hour"), ("tr", "\u0130lk saat")])
def test_fixed_lead_observations_show_the_first_hour(language: str, label: str) -> None:
    later = replace(FIXED, window=HourWindow(START, START + DAY))
    assert store_series(FIXED, series(FIXED, AT), POINT) == "stored"
    assert store_series(later, series(later, LATER, "elevation"), POINT) == "stored"
    client, operator = verified_admin()
    UserLanguagePreference.objects.create(user=operator, language=language)
    change = WeatherGridChange.objects.get()
    page = client.get(f"{INDEX}{change.pk}/").content.decode()
    assert page.count(f"<dt>{label}</dt>") == 2


def test_deactivating_a_grid_reviewer_keeps_their_name_on_the_review() -> None:
    change = grid_change()
    url = f"{INDEX}{change.pk}/"
    reviewer, actor = verified_admin()
    assert reviewer.post(url, _post(change)).status_code == 302
    User.objects.filter(pk=actor.pk).update(is_active=False)
    reader, _ = verified_admin()
    assert f"<dd>{actor.username}</dd>" in reader.get(url).content.decode()


def test_disposition_lifecycle_replay_revoked_authority_expired_session_and_roles() -> None:
    change = grid_change()
    client, operator = verified_admin()
    url = f"{INDEX}{change.pk}/"
    form = _post(change)
    assert client.get(url).status_code == 200
    assert client.get(f"{INDEX}99999999/").status_code == 404
    assert client.post(f"{INDEX}99999999/", form).status_code == 404
    assert client.post(url, form | {"reason": "arbitrary"}).status_code == 400
    assert client.post(url, form | {"expected_before_run_id": "NaN"}).status_code == 400
    for key in ("expected_before_run_id", "expected_after_run_id"):
        assert client.post(url, form | {key: "99999999"}).status_code == 409
    assert not WeatherGridDisposition.objects.exists()
    with CaptureQueriesContext(connection) as queries:
        response = client.post(url, form)
    assert response.status_code == 302
    assert response.headers["Location"] == url
    locks = [q["sql"] for q in queries if "FOR " in q["sql"] and "UPDATE" in q["sql"]]
    assert next(i for i, q in enumerate(locks) if '"auth_user"' in q) < next(
        i for i, q in enumerate(locks) if '"hosted_weather_weathergridchange"' in q
    )
    assert grid_review_summary() == GridChangeSummary(0, 0, 1, 1)
    review = WeatherGridDisposition.objects.get()
    assert (review.actor_id, review.reason) == (operator.pk, "history_checked")
    grid_run(START + 2 * DAY + timedelta(hours=6), fetched_at=LATER)
    assert client.post(url, form | {"reason": "cause_unknown"}).status_code == 409
    assert WeatherGridDisposition.objects.get().reason == "history_checked"
    assert grid_review_summary() == GridChangeSummary(1, 1, 1, 1)
    second = WeatherGridChange.objects.latest("pk")
    assert list_grid_changes().items[0].id == second.pk
    assert client.get(INDEX, {"status": "bad"}).context["page"].count == 1


def test_only_confirmed_platform_operators_outside_visits_can_review() -> None:
    change = grid_change()
    url = f"{INDEX}{change.pk}/"
    form = _post(change)
    system = make_system()
    viewer = User.objects.create(username="viewer")
    outsider = User.objects.create(username="outside")
    Membership.objects.create(user=viewer, tenant=system.tenant, role="viewer")
    for person in (None, viewer, system.member, outsider):
        client = Client()
        if person:
            client.force_login(person)
        assert client.get(INDEX).status_code in (302, 403)
        assert client.get(url).status_code in (302, 403)
        assert client.post(url, form).status_code in (302, 403)
    client, _ = expired_admin()
    assert client.get(url).status_code == 403
    assert client.post(url, form).status_code == 403
    client, _ = verified_admin(enforce_csrf_checks=True)
    assert client.get(url).status_code == 200
    assert client.post(url, form).status_code == 403
    client, _ = operator_in_visit(system.tenant)
    assert client.post(url, form).status_code == 403
    for flag in ("is_staff", "is_superuser"):
        client, operator = verified_admin()
        assert client.get(url).status_code == 200
        User.objects.filter(pk=operator.pk).update(**{flag: False})
        assert client.post(url, form).status_code in (302, 403)
    client, _ = verified_admin()
    assert client.get(url).status_code == 200
    Session.objects.filter(pk=client.session.session_key).update(expire_date=timezone.now() - DAY)
    assert client.post(url, form).status_code in (302, 403)
    assert not WeatherGridDisposition.objects.exists()


@pytest.mark.parametrize("revoke", ["account", "session", "mfa", "idle"])
def test_disposition_rechecks_authority_after_entering_the_console(
    monkeypatch: pytest.MonkeyPatch, revoke: str
) -> None:
    change = grid_change()
    url = f"{INDEX}{change.pk}/"
    client, admin = verified_admin()
    assert client.get(url).status_code == 200
    key = client.session.session_key

    def remove() -> None:
        if revoke == "account":
            User.objects.filter(pk=admin.pk).update(is_superuser=False)
        elif revoke == "session":
            Session.objects.filter(pk=key).delete()
        else:
            module = "accounts.security" if revoke == "mfa" else "platform_admin.grid_review"
            later = time.time() + idle_seconds()
            monkeypatch.setattr(f"pyracast.{module}.time", SimpleNamespace(time=lambda: later))

    response, _ = paused_in(
        monkeypatch,
        grid_cells,
        "lock_platform_operator",
        lambda: client.post(url, _post(change)),
        remove,
    )
    assert response.status_code == 403
    assert not WeatherGridDisposition.objects.exists()


def test_concurrent_operator_submissions_record_only_one_review() -> None:
    change = grid_change()
    url = f"{INDEX}{change.pk}/"
    first, actor = verified_admin()
    second, _ = verified_admin()
    response, conflict = behind_held_statement(
        lambda query: 'FROM "hosted_weather_weathergridchange"' in query and "FOR UPDATE" in query,
        lambda: first.post(url, _post(change)),
        lambda: second.post(url, _post(change) | {"reason": "cause_unknown"}),
    )
    assert (response.status_code, conflict.status_code) == (302, 409)
    assert WeatherGridDisposition.objects.get().actor_id == actor.pk


def test_grid_read_rechecks_the_account_after_console_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.platform_admin import grid_review

    client, admin = verified_admin()
    assert client.get(INDEX).status_code == 200
    response, changed = paused_in(
        monkeypatch,
        grid_review,
        "lock_platform_operator",
        lambda: client.get(INDEX),
        lambda: User.objects.filter(pk=admin.pk).update(is_staff=False),
    )
    assert changed == 1
    assert response.status_code == 403
