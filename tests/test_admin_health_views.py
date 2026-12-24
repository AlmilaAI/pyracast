from datetime import timedelta
from html import escape
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from pyracast.forecasts.models import DispatcherPhase
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRunRecheck, WeatherIncident, WeatherService
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, MeterRequirement
from pyracast.metering.official_schedules import OfficialScheduleUnitInput
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.openmeteo.series import Model
from pyracast.orchestration import waiting_steps
from pyracast.orchestration.delivery_health import CHECKS, Window, delivery_health, listed
from pyracast.orchestration.delivery_health import check as health_check
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.layout import LAYOUT_REFUSALS
from pyracast.plants.models import Plant
from pyracast.platform_admin import read_models
from pyracast.platform_admin.health import action_url
from pyracast.platform_admin.read_models import (
    PLANT_SCOPES,
    failed_morning_reasons,
    operations_context,
    plant_list_context,
    recent_work_context,
)
from pyracast.regions.models import Region, RegionStatus
from tests.support.api import verified_admin
from tests.support.delivery_health import (
    NOW,
    answering_broker,
    recent_forecast,
    weather_issue,
)
from tests.support.domain import make_system
from tests.support.job_states import fail_meter_requirements
from tests.support.metering import connected
from tests.support.method_issues import enroll, neutral_plant
from tests.support.official_schedule import stored_snapshot, verified_schedule
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.restore_hold import hold
from tests.support.weather_accounts import deny_access, seed_calls
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    TODAY,
    WeatherKey,
    WeatherScenario,
    complete_horizon,
    history_rows,
    midnight,
    missing_weather,
    seed_held,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def test_historical_health_reasons_are_visible_and_link_to_the_matching_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, plant, _ = connected(monkeypatch, mounting_type="tracking")
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    EpiasCollectionJob.objects.update(status="succeeded")
    failed = EpiasCollectionJob.objects.first()
    assert failed is not None
    failed.status = "failed"
    failed.scheduled_for = NOW - timedelta(hours=2)
    failed.last_error = "epias_provider_failure"
    failed.save()
    for index in range(22):
        EpiasCollectionJob.objects.create(
            connection=failed.connection,
            plant=plant,
            configuration=failed.configuration,
            connection_revision=failed.connection_revision,
            provider_plant=failed.provider_plant,
            target_date=failed.target_date,
            scheduled_for=NOW - timedelta(seconds=index),
            available_at=NOW,
            status="succeeded",
        )
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
        scheduled_for=NOW,
        preparation_deadline=NOW + PREPARATION_GRACE,
        available_at=NOW,
        status="sent",
        forecast_kind="saved_partial",
        forecast_complete=False,
        prepared_at=NOW,
    )
    answering_broker(monkeypatch)
    client, _ = verified_admin()
    overview = client.get("/admin/")
    summary = overview.context["health_summary"]
    assert summary.tone == "review"
    assert {check.key for check in summary.checks} == {
        "failed_metering",
        "partial_forecasts",
        "plants_not_forecast_yet",
    }
    assert overview.context["health"].healthy is False
    text = overview.content.decode()
    assert "Outcomes need review" in text
    assert "Failed production collection" in text
    assert "Forecast emails prepared with partial forecasts" in text
    assert "Scheduled in the last 24 hours" in text
    for check in summary.checks:
        assert check.action_url in text
        response = client.get(check.action_url)
        assert response.status_code == 200
        assert response.context["health_filter"].key == check.key
    filtered = client.get("/admin/operations/?issue=failed_metering")
    assert [row["id"] for row in filtered.context["metering"]] == [failed.pk]
    assert filtered.context["show_metering"] is True
    assert filtered.context["show_deliveries"] is False
    assert "Epias provider failure" in filtered.content.decode()
    assert f"/admin/plants/{system.region.pk}/#epias-title" in filtered.content.decode()
    assert failed.pk not in [row["id"] for row in operations_context()["metering"]]
    email_view = client.get("/admin/operations/?issue=partial_forecasts")
    assert [row["id"] for row in email_view.context["deliveries"]] == [delivery.pk]
    assert "Partial forecast" in email_view.content.decode()
    assert email_view.context["show_collections"] is False
    assert client.get("/admin/operations/?issue=unknown").context["health_filter"] is None
    assert operations_context("dispatch")["health_filter"] is None


def test_health_filter_lists_only_affected_plants_and_preserves_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _, _ = connected(monkeypatch)
    recent_forecast(system)
    system.account.authentication_failed_revision = system.account.credential_revision
    system.account.save(update_fields=["authentication_failed_revision"])
    client, _ = verified_admin()
    page = client.get("/admin/plants/?issue=blocked_provider_credentials")
    assert [plant.id for plant in page.context["plants"]] == [system.region.pk]
    assert page.context["health_filter"].key == "blocked_provider_credentials"
    assert 'name="issue" value="blocked_provider_credentials"' in page.content.decode()
    assert "issue=blocked_provider_credentials" in page.context["pagination_query"]
    assert (
        plant_list_context("no matching plant", "", "1", "blocked_provider_credentials")["plants"]
        == []
    )
    assert plant_list_context("", "", "1", "unknown")["health_filter"] is None
    record_dispatch_phase("notifications", NOW, "OperationalError")
    view = operations_context("dispatch")
    assert view["show_dispatch"] is True
    assert view["show_collections"] is False


@pytest.mark.parametrize(
    ("language", "label", "help_text", "reason"),
    [
        (
            "en",
            "Weather data key refused",
            "The free access did not help either, so forecasts use the weather data already "
            "stored. Check the payment or the key; access opens by itself once the service "
            "accepts the same key. Confirm a changed key in Settings.",
            "The weather data key was refused at the latest update.",
        ),
        (
            "tr",
            "Hava verisi anahtar\u0131 reddedildi",
            "Ücretsiz erişim de yan\u0131t vermedi; tahminler kay\u0131tl\u0131 hava verisiyle "
            "sürüyor. "
            "Ödemeyi veya anahtar\u0131 kontrol edin; servis ayn\u0131 anahtar\u0131 kabul edince "
            "erişim kendiliğinden aç\u0131l\u0131r. Değişen anahtar\u0131 "
            "Ayarlar sayfas\u0131nda onaylay\u0131n.",
            "Hava verisi anahtar\u0131 son güncellemede reddedildi.",
        ),
    ],
)
def test_weather_key_alarm_links_to_the_affected_plant(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str, help_text: str, reason: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=4))
    recent_forecast(system)
    weather_issue(plant, facts, NOW, refused=True)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client, _ = verified_admin()
    url = "/admin/plants/?issue=weather_key_refused"

    overview = client.get("/admin/", headers={"Accept-Language": language})
    assert overview.context["health"].counts["weather_key_refused"] == 1
    page = overview.content.decode()
    assert label in page
    assert help_text in page
    assert url in page
    filtered = client.get(url, headers={"Accept-Language": language})
    assert [row.id for row in filtered.context["plants"]] == [system.region.pk]
    assert reason in filtered.content.decode()


PLANT_ALARMS = [item.key for item in CHECKS if item.alarm and item.scope in PLANT_SCOPES]


@pytest.mark.parametrize("issue", PLANT_ALARMS)
def test_the_page_behind_every_plant_alarm_opens_and_says_why_a_plant_is_listed(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    system, _ = make_plant(monkeypatch)
    region = system.region
    monkeypatch.setattr(read_models, "listed", lambda *_: Region.objects.filter(pk=region.pk))
    if issue == waiting_steps.CHECK_KEY:
        Region.objects.filter(pk=region.pk).update(status=RegionStatus.PENDING)
    client, _ = verified_admin()

    page = client.get(action_url(issue))

    assert page.status_code == 200
    assert page.context["health_filter"].key == issue
    [plant] = page.context["plants"]
    assert plant.id == region.pk
    assert plant.issue_reasons or plant.issue_actions


@pytest.mark.parametrize(
    ("language", "issue", "reason"),
    [
        ("en", "overdue_forecast_updates", "has waited past its target time"),
        ("tr", "overdue_forecast_updates", "tahmin güncellemesi hedef süreyi aşt\u0131"),
        ("en", "failed_forecast_updates", "The update is tried again every hour"),
        ("tr", "failed_forecast_updates", "Güncelleme her saat yeniden denenir"),
    ],
)
def test_a_late_or_failed_forecast_update_is_explained_at_its_plant(
    monkeypatch: pytest.MonkeyPatch, language: str, issue: str, reason: str
) -> None:
    system, _ = make_plant(monkeypatch)
    region = system.region
    monkeypatch.setattr(read_models, "listed", lambda *_: Region.objects.filter(pk=region.pk))
    client, _ = verified_admin()

    page = client.get(action_url(issue), headers={"Accept-Language": language})

    [plant] = page.context["plants"]
    assert reason in plant.issue_reasons[0]


def method_job_of(plant: Plant, key: str) -> None:
    slot_at = NOW - timedelta(hours=2)
    fields: dict[str, dict[str, object]] = {
        "overdue_method_jobs": {"available_at": slot_at},
        "interrupted_method_jobs": {
            "available_at": slot_at,
            "status": "running",
            "lease_token": uuid4(),
            "lease_expires_at": NOW - timedelta(minutes=1),
        },
        "failed_method_jobs": {
            "available_at": slot_at,
            "status": "failed",
            "finished_at": slot_at,
            "last_error": "facts_incomplete",
        },
    }
    MethodSlotJob.objects.create(plant=plant, slot_at=slot_at, **fields[key])


@pytest.mark.parametrize(
    ("key", "language", "label", "help_text", "reason"),
    [
        (
            "overdue_method_jobs",
            "en",
            "Delayed morning updates",
            "The morning forecast has not started. Look at the dispatcher and worker services "
            "on the server.",
            "The morning update is waiting past its time.",
        ),
        (
            "overdue_method_jobs",
            "tr",
            "Geciken sabah g\u00fcncellemeleri",
            "Sabah tahmini ba\u015flamad\u0131. "
            "Sunucuda dispatcher ve worker servislerine bak\u0131n.",
            "Sabah g\u00fcncellemesi zaman\u0131 ge\u00e7ti\u011fi h\u00e2lde bekliyor.",
        ),
        (
            "interrupted_method_jobs",
            "en",
            "Interrupted morning updates",
            "Check the dispatcher and worker; the dispatcher recovers expired leases.",
            "The morning update was interrupted.",
        ),
        (
            "interrupted_method_jobs",
            "tr",
            "Kesintiye u\u011frayan sabah g\u00fcncellemeleri",
            "Zamanlay\u0131c\u0131 ve i\u015fleyici servislerini kontrol edin; kesintiye "
            "u\u011frayan i\u015fler otomatik kurtar\u0131l\u0131r.",
            "Sabah g\u00fcncellemesi kesintiye u\u011frad\u0131.",
        ),
        (
            "failed_method_jobs",
            "en",
            "Failed morning updates",
            "The list gives the reason.",
            "Morning update of 12 Nov 2026, 14:00: the plant's details are incomplete.",
        ),
        (
            "failed_method_jobs",
            "tr",
            "Ba\u015far\u0131s\u0131z sabah g\u00fcncellemeleri",
            "Nedeni listede yaz\u0131yor.",
            "12 Kas 2026, 14:00 sabah g\u00fcncellemesi: santralin bilgileri eksik.",
        ),
    ],
)
def test_a_morning_update_check_links_to_its_plant_and_says_why_it_is_listed(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    language: str,
    label: str,
    help_text: str,
    reason: str,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    recent_forecast(system)
    method_job_of(plant, key)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client, _ = verified_admin()
    url = f"/admin/plants/?issue={key}"

    overview = client.get("/admin/", headers={"Accept-Language": language})
    assert overview.context["health"].counts[key] == 1
    page = overview.content.decode()
    assert escape(label) in page
    assert escape(help_text) in page
    assert url in page
    filtered = client.get(url, headers={"Accept-Language": language})
    assert [row.id for row in filtered.context["plants"]] == [system.region.pk]
    assert escape(reason) in filtered.content.decode()


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("facts_incomplete", "the plant's details are incomplete."),
        ("no_configuration", "the plant has no technical details."),
        ("too_few_members", "too few weather runs arrived."),
        ("attempts_exhausted", "all attempts were used up."),
        ("method_error", "the forecast could not be calculated."),
        ("compute_budget", "compute_budget"),
    ],
)
def test_the_plant_list_gives_the_reason_of_each_failed_morning_update(
    monkeypatch: pytest.MonkeyPatch, code: str, reason: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    recent_forecast(system)
    method_job_of(plant, "failed_method_jobs")
    MethodSlotJob.objects.filter(plant=plant).update(last_error=code)
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    page = verified_admin()[0].get("/admin/plants/?issue=failed_method_jobs")

    assert escape(f"Morning update of 12 Nov 2026, 14:00: {reason}") in page.content.decode()


@pytest.mark.parametrize(
    ("age", "code"),
    [
        (timedelta(hours=3), LAYOUT_REFUSALS[0]),
        (timedelta(days=1, seconds=1), "facts_incomplete"),
    ],
)
def test_the_failed_morning_list_shows_exactly_what_its_alarm_counts(
    monkeypatch: pytest.MonkeyPatch, age: timedelta, code: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    window = Window(NOW, timedelta(minutes=5))
    failed_updates = health_check("failed_method_jobs")
    uncounted = NOW - age
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=uncounted,
        available_at=uncounted,
        finished_at=uncounted,
        status="failed",
        last_error=code,
    )

    assert not listed(failed_updates, window).exists()
    assert failed_morning_reasons(window) == {}

    method_job_of(plant, "failed_method_jobs")

    assert [region.pk for region in listed(failed_updates, window)] == [system.region.pk]
    reasons = failed_morning_reasons(window)
    assert list(reasons) == [system.region.pk]
    assert len(reasons[system.region.pk]) == 1


def test_metering_periods_publication_waits_and_email_content_are_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _, _ = connected(monkeypatch)
    job = EpiasCollectionJob.objects.first()
    assert job is not None
    job.source_kind = "settlement_injection"
    job.period_end_day = job.target_date + timedelta(days=29)
    job.status = "awaiting_publication"
    job.last_error = "unpublished_data"
    job.scheduled_for = NOW + timedelta(seconds=1)
    job.save()
    context = recent_work_context(region_id=system.region.pk, limit=50)
    row = next(row for row in context["metering"] if row["id"] == job.pk)
    assert row["status_label"] == "Waiting for provider publication"
    assert row["source_label"] == "Settlement production"
    assert row["period_end_day"] == job.period_end_day
    assert row["error_label"] == ""
    job.refresh_from_db()
    assert job.last_error == "unpublished_data"
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=NOW)
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.binding.region_revision,
        scheduled_for=NOW,
        preparation_deadline=NOW + PREPARATION_GRACE,
        available_at=NOW,
        forecast_kind="unavailable",
        prepared_at=NOW,
    )
    assert recent_work_context()["deliveries"][0]["forecast_status"] == "Forecast unavailable"
    client, _ = verified_admin()
    response = client.get("/admin/operations/")
    assert response.status_code == 200
    assert "Waiting for provider publication" in response.content.decode()


@pytest.mark.usefixtures("paid_road_only")
def test_a_weather_stop_links_only_affected_points_to_settings(
    weather: WeatherScenario,
) -> None:
    page = weather.client.get("/admin/")
    assert "weather_history_stopped" in page.context["health"].counts
    local = weather.plant("Stopped tracking plant")
    new = weather.plant("New tracking plant", longitude=35.10)
    idle = weather.plant("Tracking plant without work", longitude=35.20)
    for plant in (local, new):
        weather.connect(plant)
    stopped = weather_feed(
        local, "stopped", calls=3, failures=6, stop_reason="provider_unavailable"
    )
    weather_feed(new, "active")
    plan = verified_schedule(
        make_system(),
        TODAY - timedelta(days=1),
        AS_OF,
        name="Plant awaiting plan confirmation",
        site_id="awaiting-plan-confirmation",
        latitude=38,
        provider_plant_id=788,
        plant_eic="40W000000000788C",
        unit=OfficialScheduleUnitInput(31, 843, "40W000000000843U"),
    )
    stored_snapshot(plan, TODAY, AS_OF)

    before = delivery_health(AS_OF)
    assert before.alarms["weather_history_stopped"] == 1
    issue = "/admin/settings/?issue=weather_history_stopped#weather-history"
    overview = weather.client.get("/admin/")
    assert "Weather access refused or collection stopped" in overview.content.decode()
    assert (
        "While the paid access is refused, weather comes from the free access and forecasts go on."
        in overview.content.decode()
    )
    assert issue in overview.content.decode()
    assert "Plant schedule (KGÜP)" in overview.content.decode()
    assert "Confirm basis" in overview.content.decode()
    plan_url = reverse("admin:workspace_official_schedules", args=(plan.plant.region_id,))
    assert f'href="{plan_url}#basis-title"' in overview.content.decode()
    filtered = weather.client.get(issue)
    assert [plant.id for plant in filtered.context["weather_points"]] == [stopped.pk]
    assert "Stopped: The weather service is not responding" in filtered.content.decode()
    assert 'value="retry_weather_feed"' in filtered.content.decode()

    deny_access(AS_OF)
    held = weather.client.get(issue, headers={"Accept-Language": "tr"})
    assert delivery_health(AS_OF).alarms["weather_history_stopped"] == 2
    assert {plant.id for plant in held.context["weather_points"]} == {stopped.pk}
    assert held.content.decode().count("Hava verisi erişimi reddedildi") == 1
    assert "Olay\u0131 kapat" in held.content.decode()
    assert weather.feeds(idle).get() not in held.context["weather_points"]
    assert "retry_weather_feed" not in held.content.decode()
    assert 'id="weather-history"' in weather.page(new, "tr")


def test_limit_count_and_filtered_points_include_suspended_locations(
    weather: WeatherScenario,
) -> None:
    assert "weather_history_load_limit" in delivery_health(AS_OF).counts
    both = weather.plant("Both limits")
    month_only = weather.plant("Monthly limit only", longitude=35.10)
    inactive = weather.plant("Suspended plant", longitude=35.20)
    recent = TODAY - timedelta(days=1)
    complete = weather.plant("Plant with complete weather", longitude=35.30, first=recent)
    for plant in (both, month_only, inactive, complete):
        weather.connect(plant)
    limited = weather_feed(both, calls=2)
    weather_feed(month_only, calls=1)
    suspended = weather_feed(inactive, calls=2)
    keys = complete_horizon(ANNUAL_FLOOR)
    weather_feed(complete, calls=2)
    seed_held(complete, keys, fetched_at=AS_OF - HOUR)
    decide_review(weather.admin, inactive.region_id, ReviewDecision.SUSPEND, reason="Paused")
    weather.limits(2, 3)
    seed_calls(TODAY.replace(day=1), 3)
    weather.reconcile()
    key = "weather_history_load_limit"
    url = f"/admin/settings/?issue={key}#weather-history"
    overview = weather.client.get("/admin/")
    assert overview.context["health"].counts[key] == 2
    assert overview.context["health"].alarms.get(key) is None
    check = (
        overview.content.decode()
        .split("Weather collection at point limit", 1)[1]
        .split("</li>", 1)[0]
    )
    assert "Open Settings to review the point entry or monthly repair limit." in check
    assert "Scheduled in the last 24 hours" not in check
    assert url in check
    filtered = weather.client.get(url)
    assert [plant.id for plant in filtered.context["weather_points"]] == [limited.pk, suspended.pk]
    assert filtered.content.decode().count("Initial limit reached") == 2
    panel = weather.page(both)
    assert 'href="/admin/settings/#weather-history"' in panel
    assert "Initial limit reached" in panel
    assert "Monthly limit reached" not in panel
    assert 'value="retry_weather_feed"' not in panel
    month_panel = weather.page(month_only, "tr")
    assert "Ayl\u0131k s\u0131n\u0131ra ulaş\u0131ld\u0131" in month_panel
    assert "Oca" in month_panel
    assert "Ayarlarda yönet" in month_panel

    weather.limits(3, 3)
    weather.reconcile()
    assert delivery_health(AS_OF).counts[key] == 0
    assert not weather.client.get(url).context["weather_points"]
    assert "Monthly limit reached" in weather.page(both)


def test_preparation_without_a_load_does_not_require_a_weather_hold(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(mounting="fixed")
    holds = WeatherIncident.objects.filter(status="open")

    assert "Not needed" in weather.page(plant)
    assert not holds.exists()


@pytest.mark.parametrize(
    ("state", "label"),
    [
        ("queued", "Scheduled for weather collection"),
        ("loading", "Collecting"),
        ("retry", "Next attempt:"),
        ("waiting", "Waiting for production data"),
        ("ready", "Ready"),
        ("not-needed", "Not needed"),
        ("request_refused", "Stopped: The weather service refused the requests"),
        ("unreadable_response", "Stopped: The response could not be read"),
        ("provider_run_empty", "Stopped: The weather service returned no data"),
        ("processing_failed", "Stopped: Weather history could not be processed"),
    ],
)
def test_plant_preparation_distinguishes_weather_history_states(
    weather: WeatherScenario, state: str, label: str
) -> None:
    plant = weather.plant(mounting="fixed" if state == "not-needed" else "tracking")
    page = weather.page(plant)
    assert 'id="weather-history"' in page
    if state != "not-needed":
        link = weather.connect(plant, measured=state != "waiting")
        if state == "waiting":
            fail_meter_requirements(
                MeterRequirement.objects.filter(
                    epiascollectionjob__connection=link, status="pending"
                ),
                now=AS_OF,
                mode="sent_failure",
                extra_live_due=lambda *_: False,
                competing=(),
                expect_next=None,
            )
            EpiasCollectionJob.objects.filter(connection=link).delete()
        elif state == "ready":
            seed_held(plant, complete_horizon(ANNUAL_FLOOR), fetched_at=AS_OF - HOUR)
        elif state == "retry":
            weather_feed(plant, "active", calls=2, next_attempt_at=AS_OF + HOUR)
        elif state == "loading":
            weather_feed(
                plant, "collecting", lease_token=uuid4(), lease_expires_at=AS_OF + HOUR, attempts=1
            )
        elif label.startswith("Stopped:"):
            weather_feed(plant, "stopped", calls=1, stop_reason=state)
        else:
            weather_feed(plant, "active")
    rendered = weather.page(plant)
    assert "Preparation" in rendered
    assert "Weather history" in rendered
    assert label in rendered
    if state == "retry":
        assert "14:00" in rendered
    assert ("Manage in settings" in rendered) == label.startswith("Stopped:")
    assert "retry_weather" not in rendered


def test_weather_history_counts_the_window_and_lets_held_data_win_over_a_recheck(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    weather.connect(plant)
    assert 'id="weather-history"' in weather.page(plant)
    keys = sorted(
        (key for key in complete_horizon(ANNUAL_FLOOR) if key.kind == "single_run"),
        key=lambda key: (key.first_hour, key.model),
    )
    for key in keys[:3]:
        HostedRunRecheck.objects.create(
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            recorded_at=AS_OF - HOUR,
            cause="mature_confirmed_absence",
            due_at=AS_OF - HOUR + timedelta(days=30),
        )
    seed_held(plant, keys[:1], fetched_at=AS_OF - HOUR)
    weather_feed(plant, calls=2)
    page = weather.page(plant)
    assert "1 of 1,984 records ready" in page
    assert "2 records awaiting recheck" in page
    assert "records unavailable" not in page
    seed_held(plant, keys[1:2], fetched_at=AS_OF - HOUR)
    assert "2 of 1,984 records ready" in weather.page(plant)
    assert "1 record awaiting recheck" in weather.page(plant)
    assert "1 kay\u0131t yeniden kontrol edilmeyi bekliyor" in weather.page(plant, "tr")


@pytest.mark.parametrize(
    ("language", "totals", "previous_calls", "current_calls", "pending", "next_attempt"),
    [
        (
            "en",
            "26 of 28 records ready",
            "Calls in previous load: 2",
            "0 calls in this load",
            "2 records awaiting recheck",
            "Next attempt:",
        ),
        (
            "tr",
            "28 kayd\u0131n 26 tanesi haz\u0131r",
            "Önceki yüklemedeki çağr\u0131 say\u0131s\u0131: 2",
            "Bu yüklemede 0 çağr\u0131",
            "2 kay\u0131t yeniden kontrol edilmeyi bekliyor",
            "Sonraki deneme:",
        ),
    ],
)
def test_local_progress_hides_point_spending_and_shows_the_recheck_date(
    weather: WeatherScenario,
    language: str,
    totals: str,
    previous_calls: str,
    current_calls: str,
    pending: str,
    next_attempt: str,
) -> None:
    first = TODAY - timedelta(days=2)
    plant = weather.plant(first=first)
    weather.connect(plant)
    pair = {
        WeatherKey(Model.ECMWF_AIFS025_SINGLE, midnight(first - timedelta(days=2))),
        WeatherKey(Model.ECMWF_AIFS025_SINGLE, midnight(first - timedelta(days=2)) + 18 * HOUR),
    }
    keys = complete_horizon(first)
    assert pair <= keys
    seed_held(plant, complete_horizon(ANNUAL_FLOOR) - pair, fetched_at=AS_OF - HOUR)
    initial = weather.page(plant, language)
    assert totals in initial
    assert current_calls not in initial
    assert previous_calls not in initial

    weather.reconcile()
    load = weather.feeds(plant).get()
    weather.answer = missing_weather
    weather.slice(load.pk)
    settled = weather.page(plant, language)
    assert totals in settled
    assert previous_calls not in settled
    assert pending in settled
    assert next_attempt in settled
    assert "13:00" in settled
    assert 'value="retry_weather_feed"' not in settled
    assert delivery_health(weather.clock.now).counts.get("weather_history_no_data", 0) == 0

    connection = EpiasConnection.objects.filter(plant=plant)
    connection.update(enabled=False)
    assert weather_history_progress(plant, weather.clock.now).total == 0
    waiting = weather.page(plant, language)
    assert previous_calls not in waiting
    assert f"· {previous_calls}" not in waiting
    connection.update(enabled=True)

    weather.reconcile()
    assert previous_calls not in weather.page(plant, language)
    assert weather.feeds(plant).get().entry_complete_at
    current = weather.page(plant, language)
    assert totals in current
    assert current_calls not in current
    assert previous_calls not in current


def test_no_data_alarm_counts_one_point_across_approvals_and_suspension(
    weather: WeatherScenario,
) -> None:
    first = TODAY - timedelta(days=7)
    plant = weather.plant("Tripped plant", first=first)
    weather.connect(plant)
    horizon = complete_horizon(first)
    missed = sorted(horizon, key=lambda item: (item.first_hour, item.model))[:20]
    seed_held(plant, complete_horizon(ANNUAL_FLOOR) - set(missed), fetched_at=AS_OF - HOUR)
    weather.reconcile()
    load = weather.feeds(plant).get()
    weather.answer = missing_weather
    weather.slice(load.pk)

    key = "weather_history_no_data"
    url = f"/admin/settings/?issue={key}#weather-history"

    def shows(*plants: Plant) -> None:
        report = delivery_health(weather.clock.now)
        assert report.counts.get(key, 0) == len(plants)
        assert report.alarms.get(key, 0) == len(plants)
        response = weather.client.get(url)
        assert [row.id for row in response.context["weather_points"]] == [
            weather.feeds(item).get().pk for item in plants
        ]

    shows(plant)
    load.refresh_from_db()
    assert load.entry_complete_at
    assert load.status == "active"
    due = load.next_trial_at
    assert due is not None
    for language, heading, help_text, attempts, count in (
        (
            "en",
            "Weather collection requests returned no data",
            "At least 20 requests yielded no weather data. Check the point in Settings.",
            "Next attempt: 9 Jan 2027, 13:00",
            "20 records awaiting recheck",
        ),
        (
            "tr",
            "Hava verisi toplama isteklerinden veri al\u0131namad\u0131",
            "En az 20 istekte hava verisi al\u0131namad\u0131. "
            "Ayarlar'dan noktay\u0131 kontrol edin.",
            "Sonraki deneme: 9 Oca 2027, 13:00",
            "20 kay\u0131t yeniden kontrol edilmeyi bekliyor",
        ),
    ):
        headers = {"Accept-Language": language}
        for page in ("/admin/", "/admin/operations/"):
            response = weather.client.get(page, headers=headers)
            html = response.content.decode()
            assert heading in html
            assert escape(help_text) in html
            assert url in html
            check = next(
                item for item in response.context["health_summary"].checks if item.key == key
            )
            assert (check.category, check.recent, check.count) == ("action", False, 1)
        filtered = weather.client.get(url, headers=headers)
        assert heading in filtered.content.decode()
        assert filtered.context["health_filter"].help == help_text
        assert filtered.context["weather_points"].get() == load
        panel = weather.page(plant, language)
        assert escape(help_text) in panel
        assert attempts in panel
        assert count in panel
        assert 'value="retry_weather_feed"' not in panel

    holds = WeatherService.objects.filter(mode="paid")
    assert holds.update(rate_limited_until=AS_OF + timedelta(days=30, hours=1)) == 1
    assert "Next attempt: 9 Jan 2027, 14:00" in weather.page(plant)
    assert holds.update(rate_limited_until=None) == 1

    neighbor = weather.plant("Nearby plant", first=first)
    weather.connect(neighbor)
    assert weather.feeds(neighbor).get() == load
    assert "20 records awaiting recheck" in weather.page(neighbor)
    shows(plant)
    seed_held(neighbor, missed[:1], fetched_at=weather.clock.now)
    assert "19 records awaiting recheck" in weather.page(plant)
    shows(plant)

    other = weather.plant("Independently stopped plant", longitude=35.2, first=first)
    weather.connect(other)
    weather_feed(other, "stopped", calls=1, stop_reason="request_refused")
    shows(plant)
    assert delivery_health(weather.clock.now).alarms["weather_history_stopped"] == 1
    assert "Manage in settings" in weather.page(other)

    rows = history_rows("WeatherFeed").filter(pk=load.pk)
    assert rows.get().next_trial_at == due
    assert "Calls in previous load" not in weather.page(plant)
    rows.update(no_data_count=0, next_trial_at=None)
    shows()
    rows.update(no_data_count=20, next_trial_at=due)
    shows(plant)
    rows.update(mode="free")
    shows()
    rows.update(mode="paid")
    shows(plant)
    decide_review(weather.admin, plant.region_id, ReviewDecision.SUSPEND, reason="Paused")
    shows(neighbor)
    assert len(weather.requests) == 20


@pytest.mark.parametrize(
    ("language", "preparation", "background"),
    [
        ("en", "Plant preparation", "Background work"),
        ("tr", "Santral haz\u0131rl\u0131ğ\u0131", "Arka plan işleri"),
    ],
)
def test_dispatcher_records_name_both_preparation_and_background_work(
    weather: WeatherScenario, language: str, preparation: str, background: str
) -> None:
    assert {"reconcile", "background"} <= set(DispatcherPhase.values)
    for phase in ("reconcile", "background"):
        record_dispatch_phase(phase, AS_OF)
    records = weather.client.get(
        reverse("admin:forecasts_dispatcherstatus_changelist"),
        headers={"Accept-Language": language},
    )
    assert records.status_code == 200
    assert preparation in records.content.decode()
    assert background in records.content.decode()


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_workspace_people_never_reach_the_console_lists_of_waiting_steps(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    from django.contrib.auth.models import User
    from django.test import Client

    from pyracast.accounts.models import Membership, WorkspaceRole
    from tests.support.plant_operations import make_plant

    system, _ = make_plant(monkeypatch)
    person = system.member
    if role == "viewer":
        person = User.objects.create_user(username="viewer")
        Membership.objects.create(user=person, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    client = Client()
    client.force_login(person)

    for url in (
        reverse("admin:index"),
        f"{reverse('admin:workspace_plants')}?issue=steps_waiting_for_platform_admin",
        f"{reverse('admin:workspace_plants')}?issue=overdue_method_jobs",
        reverse("admin:workspace_plant", args=(system.region.pk,)),
    ):
        response = client.get(url)
        assert response.status_code == 302, url
        assert response["Location"].startswith(reverse("admin:login")), url


@pytest.mark.parametrize(
    ("language", "label", "help_text"),
    [
        (
            "en",
            "Background work held after a restore",
            "Nothing the restored database held open is sent and no scheduled work runs until "
            "the operator lifts the hold on the server.",
        ),
        (
            "tr",
            "Geri yüklemeden sonra arka plan işleri bekletiliyor",
            "Geri yüklenen veritaban\u0131nda bekleyen hiçbir şey gönderilmiyor; "
            "operatör bekletmeyi sunucuda kald\u0131rana kadar zamanlanm\u0131ş işler "
            "çal\u0131şm\u0131yor.",
        ),
    ],
)
def test_a_standing_restore_hold_is_the_first_health_item(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str, help_text: str
) -> None:
    system = make_system(approved=True)
    recent_forecast(system)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, NOW)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    hold()
    client, _ = verified_admin()

    overview = client.get("/admin/", headers={"Accept-Language": language})

    first = overview.context["health_summary"].checks[0]
    assert (first.key, first.label, first.help, first.category) == (
        "restore_hold",
        label,
        help_text,
        "action",
    )
    assert first.action_url.endswith("#dispatch-title")
    page = overview.content.decode()
    assert escape(label) in page


def test_operations_and_plant_console_roles_mfa_stop_hiding_and_bilingual_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    manual_mapping(system, plant)
    client, _ = verified_admin()
    for lang, indicator in (
        ("en", "In use by 1 plant"),
        ("tr", "1 santralde kullan\u0131l\u0131yor"),
    ):
        page = client.get("/admin/operations/", headers={"Accept-Language": lang})
        assert page.status_code == 200
        assert b'id="official_schedules-title"' in page.content
        assert indicator in page.content.decode()
        assert "Stop unit collection" not in page.content.decode()
        assert "Birim toplamay\u0131 durdur" not in page.content.decode()


def test_only_confirmed_operators_can_stop_and_reopen_and_resolution_needs_new_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from django.test import Client

    from pyracast.epias import EpiasError
    from pyracast.metering.models import (
        OfficialIncident,
        OfficialRequest,
        OfficialResource,
        OfficialScheduleJob,
    )
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job
    from pyracast.metering.official_schedules import revoke_official_schedule
    from tests.support.domain import NOW as AT
    from tests.support.official_schedule_jobs import TODAY as DAY_OF_PLAN

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=DAY_OF_PLAN, available_at=AT
    )
    provider.error = EpiasError("invalid_epias_schema", received=True)
    assert not run_official_schedule_job(job.pk, now=AT)
    incident = OfficialIncident.objects.get()
    unit = OfficialResource.objects.get()
    stop = reverse("admin:workspace_stop_official_unit", args=(unit.pk,))
    reopen = reverse("admin:workspace_reopen_official_unit", args=(unit.pk,))
    check = reverse("admin:workspace_check_official_incident", args=(incident.pk,))
    data = {"expected_revision": 1, "reason": "End of service"}
    client, actor = verified_admin()
    unknown = reverse("admin:workspace_stop_official_unit", args=(unit.pk + 1,))
    assert client.post(unknown, data).status_code == 404
    missing = reverse("admin:workspace_check_official_incident", args=(incident.pk + 1,))
    assert client.post(missing).status_code == 404
    assert client.get(stop).status_code == 405
    assert client.post(stop, data).status_code == 302
    assert OfficialResource.objects.get().state == "active"
    assert revoke_official_schedule(mapping.pk, actor=system.admin)
    member = Client()
    member.force_login(system.member)
    stale, _ = verified_admin(confirmed=False)
    for unauthorized in (member, stale):
        assert unauthorized.post(stop, data).status_code in (302, 403)
        assert OfficialResource.objects.get().state == "active"
    assert client.post(stop, data | {"reason": " "}).status_code == 302
    assert OfficialResource.objects.get().state == "active"
    assert client.post(stop, data).status_code == 302
    unit.refresh_from_db()
    assert (unit.state, unit.stopped_by_id, unit.revision) == ("stopped", actor.pk, 2)
    assert LogEntry.objects.filter(user=actor, change_message__contains="End of service").exists()
    page = client.get("/admin/operations/").content.decode()
    assert "End of service" in page
    assert check in page
    assert reopen in page
    assert stop not in page
    assert member.post(check).status_code in (302, 403)
    refused = stale.post(check)
    assert refused.status_code == 403
    assert "X-Console-Confirmation" in refused.headers
    assert OfficialIncident.objects.get(pk=incident.pk).last_recheck_requested_at is None
    audit = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(incident), object_id=str(incident.pk)
    )
    assert not audit.exists()
    assert not OfficialRequest.objects.filter(purpose="recheck").exists()
    assert client.post(check).status_code == 302
    assert client.post(check).status_code == 302
    assert OfficialRequest.objects.filter(purpose="recheck").count() == 1
    assert OfficialIncident.objects.get(pk=incident.pk).last_recheck_requested_at is not None
    assert audit.get().user_id == actor.pk
    assert client.post(reopen, data).status_code == 302
    assert OfficialResource.objects.get().state == "stopped"
    assert client.post(reopen, data | {"expected_revision": 2}).status_code == 302
    assert OfficialResource.objects.get().state == "active"
    assert OfficialIncident.objects.get().status == "open"


def test_a_support_visit_refuses_stop_reopen_and_check_of_an_official_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.contrib.admin.models import LogEntry

    from pyracast.epias import EpiasError
    from pyracast.metering.models import (
        OfficialIncident,
        OfficialRequest,
        OfficialResource,
        OfficialScheduleJob,
    )
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job
    from pyracast.metering.official_schedules import revoke_official_schedule
    from tests.support.domain import NOW as AT
    from tests.support.official_schedule_jobs import TODAY as DAY_OF_PLAN
    from tests.support.support_visits import operator_in_visit

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=DAY_OF_PLAN, available_at=AT
    )
    provider.error = EpiasError("invalid_epias_schema", received=True)
    assert not run_official_schedule_job(job.pk, now=AT)
    incident = OfficialIncident.objects.get()
    assert revoke_official_schedule(mapping.pk, actor=system.admin)
    active = OfficialResource.objects.get()
    stopped = OfficialResource.objects.create(
        uevcb_eic="40W000000000999Z",
        opened_at=NOW,
        state="stopped",
        stopped_at=NOW,
        stopped_by=system.admin,
        stop_reason="End of service",
    )
    controls = (
        reverse("admin:workspace_stop_official_unit", args=(active.pk,)),
        reverse("admin:workspace_reopen_official_unit", args=(stopped.pk,)),
        reverse("admin:workspace_check_official_incident", args=(incident.pk,)),
    )
    visitor, visit = operator_in_visit(system.tenant)
    entries = LogEntry.objects.filter(user=visit.user).count()
    page = visitor.get("/admin/operations/", headers={"Accept-Language": "en"}).content.decode()
    refusal = "End the active support visit before changing shared market collection."
    assert page.count(refusal) == 1

    for control in controls:
        assert control not in page
        response = visitor.post(
            control,
            {"expected_revision": 1, "reason": "Maintenance"},
            headers={"Accept-Language": "en"},
            follow=True,
        )
        assert refusal in response.content.decode()

    active.refresh_from_db()
    stopped.refresh_from_db()
    assert (active.state, stopped.state) == ("active", "stopped")
    assert not OfficialRequest.objects.filter(purpose="recheck").exists()
    assert LogEntry.objects.filter(user=visit.user).count() == entries


@pytest.mark.parametrize(
    ("language", "empty_error", "long_error"),
    [
        ("en", "Enter a reason before continuing.", "Reason must be 500 characters or fewer."),
        ("tr", "Devam etmeden önce bir gerekçe girin.", "Gerekçe en fazla 500 karakter olabilir."),
    ],
)
def test_official_unit_controls_require_bounded_reason_in_both_languages(
    language: str, empty_error: str, long_error: str
) -> None:
    from django.contrib.admin.models import LogEntry

    from pyracast.metering.models import OfficialResource

    unit = OfficialResource.objects.create(uevcb_eic="40W000000000841Z", opened_at=NOW)
    stop = reverse("admin:workspace_stop_official_unit", args=(unit.pk,))
    reopen = reverse("admin:workspace_reopen_official_unit", args=(unit.pk,))
    client, _ = verified_admin()
    headers = {"Accept-Language": language}
    for reason, expected in ((" ", empty_error), ("x" * 501, long_error)):
        response = client.post(
            stop, {"expected_revision": 1, "reason": reason}, headers=headers, follow=True
        )
        assert response.status_code == 200
        assert expected in response.content.decode()
    unit.refresh_from_db()
    assert (unit.state, unit.revision) == ("active", 1)
    assert not LogEntry.objects.exists()

    assert (
        client.post(
            stop, {"expected_revision": 1, "reason": "End of service"}, headers=headers
        ).status_code
        == 302
    )
    for reason, expected in ((" ", empty_error), ("x" * 501, long_error)):
        response = client.post(
            reopen, {"expected_revision": 2, "reason": reason}, headers=headers, follow=True
        )
        assert response.status_code == 200
        assert expected in response.content.decode()
    unit.refresh_from_db()
    assert (unit.state, unit.revision) == ("stopped", 2)
    assert LogEntry.objects.count() == 1


def test_operations_identifies_catalogue_scopes_and_explains_empty_lists() -> None:
    from pyracast.background.clock import Clock
    from pyracast.epias import EpiasError
    from pyracast.metering.official_acquisition import Acquisition
    from pyracast.metering.official_publications import OfficialPublications
    from tests.support.official_schedule_jobs import refused

    client, _ = verified_admin()
    url = "/admin/operations/"
    empty = client.get(url, headers={"Accept-Language": "en"}).content.decode()
    assert "No open plan incidents." in empty
    assert "No units enrolled." in empty
    provider = JobProvider()
    provider.refusals["units_by_org"] = refused("units_by_org", 404)
    publications = OfficialPublications(provider, Acquisition(Clock(NOW)))
    with pytest.raises(EpiasError):
        publications.schedule_units(12345, TODAY)
    for language, label in (("en", "Units by organization"), ("tr", "Kuruluşa göre birimler")):
        page = client.get(url, headers={"Accept-Language": language}).content.decode()
        assert f"{label} · 12345" in page
        assert "units_by_org" not in page


def test_incident_check_with_expired_proof_offers_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from pyracast.accounts.security import CONSOLE_PROOF

    client, _ = verified_admin(confirmed=False)
    expired = time.time() + CONSOLE_PROOF.seconds() + 1
    monkeypatch.setattr(time, "time", lambda: expired)
    response = client.post(reverse("admin:workspace_check_official_incident", args=(1,)))
    assert response.status_code == 403
    assert "X-Console-Confirmation" in response.headers
    assert b"Confirm with your authenticator" in response.content


@pytest.mark.parametrize(
    ("language", "label", "help_text", "waiting"),
    [
        (
            "en",
            "Market response changed",
            "EPİAŞ answered in a form or with values this plant cannot use, so its values "
            "were not updated. Run the market response check on the host and check the "
            "plant's capacity.",
            "Waiting for production readings",
        ),
        (
            "tr",
            "Piyasa yan\u0131t\u0131 değişti",
            "EPİAŞ bu santralin kullanamad\u0131ğ\u0131 bir biçimde ya da değerlerle "
            "yan\u0131t verdi; santralin değerleri güncellenmedi. Sunucuda "
            "piyasa yan\u0131t\u0131 denetimini "
            "çal\u0131şt\u0131r\u0131n ve santralin kapasitesini kontrol edin.",
            "Üretim verisi bekleniyor",
        ),
    ],
)
def test_market_response_changed_alarm_renders_updated_help_and_links_affected_plant(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str, help_text: str, waiting: str
) -> None:
    from dataclasses import replace
    from datetime import date
    from decimal import Decimal

    from pyracast.epias import EpiasDay, EpiasPlant
    from pyracast.metering.models import MeterEdition
    from pyracast.metering.periods import withdraw_meter_edition
    from tests.support.domain import NOW as COLLECTED
    from tests.support.metering import day_data, run_admitted_epias_job

    system, plant, link = connected(monkeypatch)
    first, second = EpiasCollectionJob.objects.filter(connection=link).order_by("-target_date")[:2]

    def refused(identity: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(identity, day)
        return replace(data, readings=(replace(data.readings[0], total=Decimal("1001")),))

    assert run_admitted_epias_job(first.pk, fetch=day_data, now=COLLECTED)
    assert not run_admitted_epias_job(second.pk, fetch=refused, now=COLLECTED)
    now = COLLECTED + timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    client, _ = verified_admin()
    headers = {"Accept-Language": language}
    url = "/admin/plants/?issue=market_response_changed"
    overview = client.get("/admin/", headers=headers)
    assert overview.context["health"].counts["market_response_changed"] == 1
    page = overview.content.decode()
    assert label in page
    assert escape(help_text) in page
    assert url in page
    filtered = client.get(url, headers=headers)
    assert [row.id for row in filtered.context["plants"]] == [plant.region_id]
    detail = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert waiting not in client.get(detail, headers=headers).content.decode()
    edition = MeterEdition.objects.get(wire_start_day=first.target_date)
    withdraw_meter_edition(
        system.admin.pk,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=edition.period_start,
        ends_at=edition.period_end,
        notice_reference="withdrawn day",
        notice_sha256="1" * 64,
        reason="Recalled",
    )
    assert waiting in client.get(detail, headers=headers).content.decode()
