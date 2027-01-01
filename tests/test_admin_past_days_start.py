"""The console page of the first past day: what a change brings, saved with who made it."""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from html import unescape

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import lock_platform_operator
from pyracast.accounts.models import SupportVisit, Tenant
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.models import WeatherPointSpend
from pyracast.method_forecasts import operator
from pyracast.method_forecasts.models import RetrospectiveUnit
from pyracast.method_forecasts.past_start_preview import (
    StartEffect,
    first_days_with_data,
    start_effect,
)
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.plants import past_start
from pyracast.plants.models import MethodIssueOrigin, PastDaysStart, PlantMethodFacts
from pyracast.plants.past_start import record_first_day
from pyracast.weather_centres.runs import Source, cloud_run
from tests.support.api import verified_admin
from tests.support.centre_weather import keep
from tests.support.concurrency import behind_open_transaction
from tests.support.meter_periods import Meter
from tests.support.metering import connect
from tests.support.method_facts import CELL_A, make_site, seed_run
from tests.support.morning import DAY, Morning
from tests.support.past_days import (
    LAST,
    QUALIFYING,
    deliver,
    planned_days,
    production_arrives,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.past_start import moved_to
from tests.support.retrospective import held_issue

pytestmark = pytest.mark.django_db(transaction=True)
JANUARY = date(2026, 1, 1)
PAGE = "admin:workspace_past_days"


def text(content: bytes) -> str:
    main = content.decode().split("<main", 1)[1]
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", main)).split())


def preview(client: Client, first: date, revision: int = 0) -> str:
    asked = {"first_day": first.isoformat(), "revision": str(revision)}
    response = client.get(reverse(PAGE), asked, HTTP_ACCEPT_LANGUAGE="tr")
    assert response.status_code == 200
    return text(response.content)


def test_a_change_is_shown_before_it_is_saved(site: Morning) -> None:
    client, admin = verified_admin()
    weather_arrives(site)
    production_arrives(site)
    page = preview(client, LAST)
    assert "1 Ocak 2026 → 1 Aralık 2026 Santraller 1 Artık hesaplanmayacak gün 2" in page  # noqa: RUF001
    assert not PastDaysStart.objects.exists()

    saved = client.post(
        reverse(PAGE), {"first_day": LAST.isoformat(), "revision": "0"}, HTTP_ACCEPT_LANGUAGE="tr"
    )
    assert saved.status_code == 302
    change = PastDaysStart.objects.get()
    assert (change.first_day, change.recorded_by) == (LAST, admin)
    page = text(client.get(reverse(PAGE), HTTP_ACCEPT_LANGUAGE="tr").content)
    assert "İlk gün Şimdi 1 Aralık 2026 Yeni ilk gün" in page  # noqa: RUF001
    assert f"1 Aralık 2026 2 Ara 2026 {change.recorded_at.astimezone(TIMEZONE):%H:%M}" in page  # noqa: RUF001
    assert admin.username in page
    page = preview(client, JANUARY, change.pk)
    assert "Santraller 1 Eklenecek gün 2 Hesaplama süresi Yaklaşık 1 dakika" in page  # noqa: RUF001


def test_the_page_says_from_when_the_days_and_the_weather_are_there() -> None:
    client, _ = verified_admin()
    page = text(client.get(reverse(PAGE), HTTP_ACCEPT_LANGUAGE="tr").content)
    assert "Şimdi 1 Ocak 2026 Hesaplanabilen ilk gün 4 Nisan 2026" in page
    assert "ECMWF IFS 2 Nisan 2026" in page
    assert "Henüz veri yok" in page
    settings_page = client.get(reverse("admin:workspace_settings"), HTTP_ACCEPT_LANGUAGE="tr")
    assert "Geçmiş günler İlk gün: 1 Ocak 2026" in text(settings_page.content)


@pytest.mark.parametrize(
    ("day", "refusal"),
    [
        ("2025-12-31", "1 Ocak 2026 ile bugün arasında bir gün seçin."),  # noqa: RUF001
        ("2100-01-01", "1 Ocak 2026 ile bugün arasında bir gün seçin."),  # noqa: RUF001
        ("2026-01-01", "İlk gün zaten bu."),
    ],
)
def test_a_day_without_a_source_or_change_is_refused(day: str, refusal: str) -> None:
    client, _ = verified_admin()
    sent = {"first_day": day, "revision": "0"}
    shown = client.get(reverse(PAGE), sent, HTTP_ACCEPT_LANGUAGE="tr")
    saved = client.post(reverse(PAGE), sent, HTTP_ACCEPT_LANGUAGE="tr")
    assert (shown.status_code, saved.status_code) == (200, 400)
    assert refusal in text(shown.content)
    assert refusal in text(saved.content)
    assert "→" not in text(shown.content)
    assert not PastDaysStart.objects.exists()


def test_a_change_made_meanwhile_is_not_overwritten() -> None:
    client, admin = verified_admin()
    assert record_first_day(admin, date(2026, 5, 1), expected=0)
    sent = {"first_day": "2026-06-01", "revision": "0"}
    page = client.post(reverse(PAGE), sent, HTTP_ACCEPT_LANGUAGE="tr", follow=True)
    assert "İlk gün bu arada değişti." in text(page.content)
    assert PastDaysStart.objects.get().first_day == date(2026, 5, 1)


def test_nothing_is_changed_during_a_support_visit(site: Morning) -> None:
    client, admin = verified_admin()
    SupportVisit.objects.create(
        user=admin,
        tenant_id=site.system.tenant.pk,
        workspace=site.system.tenant.name,
        reason="Review",
        session_digest="c" * 64,
        started_at=site.now,
        ends_at=site.now + timedelta(minutes=20),
    )
    sent = {"first_day": LAST.isoformat(), "revision": "0"}
    assert "→" not in preview(client, LAST)
    assert client.post(reverse(PAGE), sent).status_code == 403
    assert not PastDaysStart.objects.exists()


def loses_the_right(admin: User) -> None:
    User.objects.filter(pk=admin.pk).update(is_superuser=False)


def opens_a_support_visit(admin: User) -> None:
    lock_platform_operator(admin.pk)
    now = timezone.now()
    SupportVisit.objects.create(
        user=admin,
        tenant_id=Tenant.objects.create(name="Firm").pk,
        workspace="Firm",
        reason="Review",
        session_digest="c" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=20),
    )


@pytest.mark.parametrize("meanwhile", [loses_the_right, opens_a_support_visit])
def test_nobody_saves_who_may_no_longer_when_it_is_written(
    meanwhile: Callable[[User], None],
) -> None:
    client, admin = verified_admin()
    sent = {"first_day": "2026-06-01", "revision": "0"}
    _, saved = behind_open_transaction(
        lambda: meanwhile(admin), lambda: client.post(reverse(PAGE), sent), expect_waiter="blocks"
    )
    assert saved.status_code == 403
    assert not PastDaysStart.objects.exists()


def test_a_member_does_not_see_the_page(site: Morning) -> None:
    client = Client()
    client.force_login(site.system.member)
    assert client.get(reverse(PAGE)).status_code != 200


def test_days_that_have_a_forecast_are_not_counted(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    assert start_effect(LAST + DAY, site.now) == StartEffect(1, 3)
    planned_days(site)
    unit = RetrospectiveUnit.objects.get(target_date=QUALIFYING[1])
    deliver_retrospective_unit(unit.pk)
    assert start_effect(LAST + DAY, site.now) == StartEffect(1, 2)
    deliver(site)
    assert start_effect(LAST + DAY, site.now) == StartEffect(0, 0)
    assert start_effect(date(2026, 3, 1), site.now) == StartEffect(0, 0)


def test_a_metered_plant_counts_from_the_months_that_will_be_asked_for(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    old = date(2019, 6, 1)
    _, admin, *_, metered = make_site(first_day=old, approved_at=now, label="metered")
    make_site(first_day=old, approved_at=now, label="without readings")
    make_site(first_day=old, approved_at=now, label="far", latitude=38.5, longitude=33.5)
    connect(metered, admin, Meter(settlement=77))
    operator.reconcile_method_facts(now)
    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    october = date(2026, 10, 1)
    assert start_effect(october, now) == StartEffect(1, (october - JANUARY).days)


def test_the_days_that_an_earlier_learning_calculates_again_are_counted(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    client, _ = verified_admin()
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    october = date(2026, 10, 1)
    moved_to(october)
    *_, plant = make_site(first_day=date(2019, 6, 1), approved_at=now)
    operator.reconcile_method_facts(now)
    facts = PlantMethodFacts.objects.get(plant=plant)
    for offset in range(3):
        day = october + offset * DAY
        held_issue(facts, day=day, slot=day_ahead_slot(day).slot_at, issued_at=now)
    # Readers see what was issued live for this day, so its estimate is left alone.
    live, slot = day + DAY, day_ahead_slot(day + DAY).slot_at
    held_issue(facts, day=live, slot=slot, origin=MethodIssueOrigin.LIVE, issued_at=slot)
    held_issue(facts, day=live, slot=slot + timedelta(hours=1, minutes=10), issued_at=now)
    revision = PastDaysStart.objects.get().pk
    # Its learning moves within the year that every plant learns from.
    assert start_effect(october - DAY, now) == StartEffect(0, 0)
    assert start_effect(october + DAY, now) == StartEffect(0, 0)

    monkeypatch.setattr(past_start, "FIRST_DAY_WITH_WEATHER", JANUARY)
    assert start_effect(JANUARY, now) == StartEffect(1, 0, renewed=3)
    page = preview(client, JANUARY, revision)
    assert "Eklenecek gün 0 Yeniden hesaplanacak gün 3 Hesaplama süresi Yaklaşık" in page  # noqa: RUF001

    moved_to(JANUARY)
    operator.reconcile_method_facts(now)
    reconcile_retrospective(now)
    assert not RetrospectiveUnit.objects.exists()
    WeatherPointSpend.objects.update(extension_complete_at=now, extension_next_work_at=None)
    reconcile_retrospective(now)
    assert RetrospectiveUnit.objects.filter(status="pending").count() == 3


def test_an_earlier_setting_that_adds_no_day_still_counts_what_learns_from_it(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    seed_run(*CELL_A, fetched_at=now)
    april = date(2026, 4, 4)
    moved_to(april)
    *_, plant = make_site(first_day=date(2019, 6, 1), approved_at=now)
    operator.reconcile_method_facts(now)
    held_issue(PlantMethodFacts.objects.get(plant=plant), day=april, issued_at=now)
    assert start_effect(JANUARY, now) == StartEffect(0, 0)
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    assert start_effect(JANUARY, now) == StartEffect(1, 0, renewed=1)


def test_each_source_begins_with_its_first_kept_run() -> None:
    keep(Site(*CELL_A, 0), cloud_run(date(2026, 5, 4)), cloud_run(date(2026, 5, 3)))
    first = first_days_with_data()
    assert first[Source.CLOUD_LAYERS] == date(2026, 5, 3)
    assert first[Source.MET_OFFICE] is None
    assert first[Source.GFS] == date(2026, 4, 2)


def test_with_the_whole_archive_the_models_begin_where_the_first_day_reads_them(
    settings: LazySettings,
) -> None:
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    first = first_days_with_data()
    assert first[Source.IFS] == first[Source.AIFS] == date(2025, 12, 30)
    assert first[Source.GFS] == date(2026, 1, 1)
