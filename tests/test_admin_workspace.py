import math
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.apps import apps
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Tenant
from pyracast.forecasts.models import DispatcherStatus, RequestAttempt
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.operations import set_recipient_limit
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.plants.models import Plant, PlantSubmission
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin.read_models import (
    MEAN_EARTH_RADIUS_KM,
    distance_km,
    operations_context,
    overview_context,
    plant_list_context,
    recent_activity_context,
    recent_work_context,
    review_context,
    summarize_plant,
    workspace_regions,
)
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.operations import request_location_change
from pyracast.regions.review import set_review_status
from tests.support.admin_setup import (
    admin_system,
    form_fields,
    plant_without_declaration,
    setup_input,
    submitted_plant,
)
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker, recent_forecast
from tests.support.domain import declared_start, make_system, plant_today, with_provider_site
from tests.support.notifications import freeze, ready
from tests.support.plant_operations import make_plant
from tests.support.weather_accounts import seed_calls

pytestmark = pytest.mark.django_db(transaction=True)


def test_delivery_admin_displays_shared_schedule_without_edit_permission() -> None:
    delivery = ready()
    client, _ = verified_admin()
    response = client.get(
        reverse("admin:notifications_notificationdelivery_change", args=(delivery.pk,))
    )
    assert response.status_code == 200
    assert response.context["original"].schedule_id == delivery.schedule_id
    assert response.context["has_change_permission"] is False


def test_the_plant_record_shows_nothing_of_the_retired_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    client, _ = verified_admin()
    page = client.get(reverse("admin:plants_plant_change", args=(plant.pk,)))
    assert page.status_code == 200
    assert plant.name in page.content.decode()
    assert "calibration" not in page.content.decode().lower()


def decision_input(region: Region, action: str, **changes: Any) -> dict[str, Any]:
    return {
        "expected_revision": region.revision,
        "expected_status": region.status,
        "action": action,
        **({"decision_reason": "A review reason."} if action in {"reject", "suspend"} else {}),
        **changes,
    }


@pytest.mark.parametrize(
    "identity", ["anonymous", "member", "staff", "unverified_admin", "inactive"]
)
def test_workspace_requires_live_verified_platform_administrator(identity: str) -> None:
    system = make_system()
    client = Client()
    if identity == "inactive":
        client, user = verified_admin()
        user.is_active = False
        user.save(update_fields=("is_active",))
    elif identity != "anonymous":
        user = User.objects.create_user(
            username=f"workspace-{identity}",
            is_staff=identity in {"staff", "unverified_admin"},
            is_superuser=identity == "unverified_admin",
        )
        client.force_login(user)
    for url in (
        "/admin/",
        "/admin/plants/",
        f"/admin/plants/{system.region.pk}/",
        "/admin/operations/",
        "/admin/settings/",
        f"/admin/plants/{system.region.pk}/decision/",
        reverse("admin:workspace_retrospective", args=(system.region.pk,)),
        reverse("admin:workspace_retrospective_progress", args=(system.region.pk,)),
        reverse("admin:workspace_retrospective_preview", args=(system.region.pk,)),
    ):
        assert client.get(url).status_code == 302
        assert client.post(url, {"max_recipients": 50}).status_code == 302
    assert not NotificationSettings.objects.exclude(max_recipients=5).exists()
    assert system.region.status == "pending"


def test_workspace_search_filters_pagination_and_safe_cross_company_summaries() -> None:
    system = admin_system()
    submitted_plant(system)
    other = Tenant.objects.create(name="Different company")
    for index in range(21):
        Region.objects.create(
            tenant=other,
            name=f"Other {index}",
            latitude=39.9 + index / 100,
            longitude=32.8,
            timezone="Europe/Istanbul",
            status="suspended",
        )
    Region.objects.create(
        tenant=other,
        name="Deleted",
        latitude=40.2,
        longitude=32.8,
        timezone="Europe/Istanbul",
        deleted_at=timezone.now(),
    )
    context = plant_list_context("", "unknown", "2")
    assert context["page_obj"].paginator.count == 22
    assert len(context["plants"]) == 2
    assert context["status"] == ""
    assert len(plant_list_context("Customer solar", "pending", "invalid")["plants"]) == 1
    assert len(plant_list_context("Different", "suspended", "999")["plants"]) == 1
    assert plant_list_context("no-match", "approved", "1")["plants"] == []
    summary = asdict(summarize_plant(workspace_regions().get(pk=system.region.pk)))
    assert summary["plant_name"] == "Customer solar park"
    assert summary["company"] == "Tenant"
    assert "encrypted_api_key" not in str(summary)
    overview = overview_context()
    assert len(overview["review_plants"]) == 1


def test_connection_validation_and_latest_forecast_are_independent_of_provider_collection() -> None:
    system = with_provider_site(make_system(approved=True))
    recent_forecast(system)
    assert summarize_plant(workspace_regions().get(pk=system.region.pk)).latest_issue_at is None
    assert summarize_plant(workspace_regions().get(pk=system.region.pk)).connection == "Healthy"
    system.account.authentication_failed_revision = system.account.credential_revision
    system.account.save(update_fields=("authentication_failed_revision",))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs attention"
    )
    system.account.authentication_failed_revision = None
    system.account.request_blocked_until = timezone.now() + timedelta(hours=1)
    system.account.save(update_fields=("authentication_failed_revision", "request_blocked_until"))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection == "Provider delay"
    )
    system.account.request_blocked_until = timezone.now() - timedelta(hours=1)
    system.account.save(update_fields=("request_blocked_until",))
    assert summarize_plant(workspace_regions().get(pk=system.region.pk)).connection == "Healthy"
    system.binding.validated_credential_revision = 99
    system.binding.save(update_fields=("validated_credential_revision",))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs validation"
    )
    system.binding.validated_at = system.binding.validated_credential_revision = None
    system.binding.save(update_fields=("validated_at", "validated_credential_revision"))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs validation"
    )
    system.binding.health = "error"
    system.binding.save(update_fields=("health",))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs attention"
    )
    system.binding.health = "healthy"
    system.binding.save(update_fields=("health",))
    system.account.enabled = False
    system.account.save(update_fields=("enabled",))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs attention"
    )
    system.account.enabled = True
    system.account.authorized_at = None
    system.account.save(update_fields=("enabled", "authorized_at"))
    assert (
        summarize_plant(workspace_regions().get(pk=system.region.pk)).connection
        == "Needs attention"
    )
    empty = Region.objects.create(
        tenant=system.tenant, name="Empty", latitude=1, longitude=1, timezone="UTC"
    )
    summary = summarize_plant(workspace_regions().get(pk=empty.pk))
    assert summary.connection == ""
    assert summary.plant_name == "Empty"
    assert summary.latest_issue_at is None


def test_workspace_gets_render_without_provider_or_mail_io(monkeypatch: pytest.MonkeyPatch) -> None:
    system = admin_system()
    client, _ = verified_admin()

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("GET attempted provider or email I/O")

    monkeypatch.setattr("pyracast.platform_admin.plant_review.adapter_for", unexpected)
    monkeypatch.setattr("django.core.mail.send_mail", unexpected)
    for url in (
        "/admin/",
        "/admin/plants/?q=Site&status=pending&page=1",
        f"/admin/plants/{system.region.pk}/",
        "/admin/operations/",
        "/admin/settings/",
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert b"original-fixture-key" not in response.content
        assert system.account.encrypted_api_key.encode() not in response.content
    assert not RequestAttempt.objects.exists()
    assert not NotificationDelivery.objects.exists()


def test_settings_are_validated_audited_and_stale_safe() -> None:
    client, _ = verified_admin()
    url = reverse("admin:workspace_settings")
    NotificationSettings.objects.all().delete()
    assert client.get(url).context["recipient_limit"] == 5
    assert not NotificationSettings.objects.exists()
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies
    assert csrf.post(url, {"max_recipients": 8, "expected_max_recipients": 5}).status_code == 403
    assert client.post(url, {"max_recipients": 8, "expected_max_recipients": 5}).status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8
    assert "from 5 to 8" in LogEntry.objects.get().change_message
    for value in (0, -1, 32768, "invalid"):
        assert (
            client.post(url, {"max_recipients": value, "expected_max_recipients": 8}).status_code
            == 400
        )
    assert client.post(url, {"max_recipients": 9, "expected_max_recipients": 5}).status_code == 400
    assert client.post(url, {"max_recipients": 8, "expected_max_recipients": 8}).status_code == 302
    assert LogEntry.objects.count() == 1
    assert NotificationSettings.objects.get().max_recipients == 8
    assert client.put(url, {}).status_code == 405


def test_the_recipient_limit_offers_and_takes_at_most_the_recipients_of_one_message() -> None:
    client, operator = verified_admin()
    url = reverse("admin:workspace_settings")
    field = client.get(url).context["settings_form"]["max_recipients"]
    above = {"max_recipients": 101, "expected_max_recipients": 5}

    assert 'max="100"' in str(field)
    assert client.post(url, above).status_code == 400
    with pytest.raises(ValidationError):
        set_recipient_limit(operator, 101, expected=5)
    assert not NotificationSettings.objects.exclude(max_recipients=5).exists()
    assert client.post(url, above | {"max_recipients": 100}).status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 100


def test_settings_audit_failure_rolls_back_value(monkeypatch: pytest.MonkeyPatch) -> None:
    system = make_system()
    NotificationSettings.objects.get_or_create(pk=1)

    def fail(*args: object, **kwargs: object) -> None:
        raise DatabaseError("synthetic failure")

    monkeypatch.setattr(LogEntry.objects, "create", fail)
    with pytest.raises(DatabaseError):
        set_recipient_limit(system.admin, 9, expected=5)
    assert NotificationSettings.objects.get().max_recipients == 5


WEATHER_DEFAULTS = (2_500, 10_000)
WEATHER_SAVE = "save_weather_history"
WRITE_WEATHER_LIMITS = (
    "UPDATE hosted_weather_weatherhistorysettings "
    "SET calls_per_point_entry = %s, calls_per_month = %s"
)


def weather_limits() -> tuple[int, int]:
    model = apps.get_model("hosted_weather", "WeatherHistorySettings")
    return model.objects.values_list("calls_per_point_entry", "calls_per_month").get()


def save_weather_form(
    previous: dict[str, str], limits: tuple[int | str, int | str]
) -> dict[str, int | str]:
    return dict(previous) | {
        "action": WEATHER_SAVE,
        "calls_per_point_entry": limits[0],
        "calls_per_point_repair_month": min(500, int(limits[1]))
        if isinstance(limits[1], int) and limits[1] > 0
        else 500,
        "calls_per_month": limits[1],
    }


@pytest.fixture
def weather_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 10, 8, tzinfo=UTC))
    models = apps.all_models["hosted_weather"]
    models["weatherhistorysettings"]._default_manager.update_or_create(
        pk=1,
        defaults={
            "calls_per_point_entry": WEATHER_DEFAULTS[0],
            "calls_per_month": WEATHER_DEFAULTS[1],
        },
    )
    seed_calls(month=date(2026, 12, 1), calls=9_600)


def december_calls() -> int:
    model = apps.get_model("hosted_weather", "WeatherUsage")
    return model.objects.values_list("calls", flat=True).get(utc_date=date(2026, 12, 1))


def test_weather_limits_have_their_own_form_and_stale_guard(weather_settings: None) -> None:
    client, operator = verified_admin()
    url = reverse("admin:workspace_settings")
    page = client.get(url)
    seen = form_fields(page.content, WEATHER_SAVE)
    assert (seen["expected_calls_per_point_entry"], seen["expected_calls_per_month"]) == (
        "2500",
        "10000",
    )
    assert seen["expected_calls_per_point_repair_month"] == "500"
    assert weather_limits() == WEATHER_DEFAULTS
    assert december_calls() == 9_600
    assert "Used this month: 9,600 of 10,000" in page.content.decode()
    assert b"The per-point initial limit cannot exceed the monthly limit." in page.content
    assert b'aria-describedby="id_calls_per_point_entry_helptext"' in page.content

    saved = client.post(url, save_weather_form(seen, (2_000, 8_000)), follow=True)
    assert saved.redirect_chain == [(f"{url}#weather-history", 302)]
    weather_form = saved.content.split(b'id="weather-history"', 1)[1].split(b"</section>", 1)[0]
    assert b"Weather collection call limits saved." in weather_form
    assert weather_limits() == (2_000, 8_000)
    stale = client.post(url, save_weather_form(seen, (3_000, 9_000)))
    assert stale.status_code == 400
    assert "Reload this page before saving" in stale.content.decode()
    assert weather_limits() == (2_000, 8_000)
    repeated = client.post(url, save_weather_form(seen, (2_000, 8_000)))
    assert repeated.status_code == 302
    assert december_calls() == 9_600
    audit = LogEntry.objects.get()
    assert audit.user == operator
    assert audit.content_type is not None
    assert audit.content_type.model == "weatherhistorysettings"


@pytest.mark.parametrize(
    ("language", "load_label", "month_label", "maximum"),
    [
        (
            "en",
            "Initial call limit per point",
            "Monthly call limit",
            "Ensure this value is less than or equal to {bound}.",
        ),
        (
            "tr",
            "Nokta baş\u0131na başlang\u0131ç çağr\u0131 s\u0131n\u0131r\u0131",
            "Ayl\u0131k çağr\u0131 s\u0131n\u0131r\u0131",
            "Bu değerin {bound} değerinden az veya eşit olduğuna emin olun.",
        ),
    ],
)
def test_weather_limit_errors_name_the_field_and_its_bound_in_each_language(
    weather_settings: None, language: str, load_label: str, month_label: str, maximum: str
) -> None:
    client, _ = verified_admin()
    url = reverse("admin:workspace_settings")
    headers = {"Accept-Language": language}
    page = client.get(url, headers=headers)
    assert load_label in page.content.decode()
    assert month_label in page.content.decode()
    if language == "tr":
        assert "Bu ay kullan\u0131lan: 9.600 / 10.000" in page.content.decode()
    seen = form_fields(page.content, WEATHER_SAVE)
    for (load, month), field, bound in (
        ((2_500, 1_000_001), "calls_per_month", 1_000_000),
        ((2_500, 4_000_001), "calls_per_month", 1_000_000),
        ((10_001, 10_000), "calls_per_point_entry", 10_000),
        ((2_500, 2_499), "calls_per_point_entry", 2_499),
    ):
        response = client.post(url, save_weather_form(seen, (load, month)), headers=headers)
        assert response.status_code == 400
        assert maximum.format(bound=bound) in response.content.decode()
        with translation.override(language):
            errors = response.context["weather_history_form"].errors
            assert dict(errors) == {field: [maximum.format(bound=bound)]}
        assert weather_limits() == WEATHER_DEFAULTS
        assert december_calls() == 9_600
        assert not LogEntry.objects.exists()


@pytest.mark.parametrize(("load", "month"), [(1, 1), (10_000, 10_000), (1_000_000, 1_000_000)])
def test_inclusive_weather_limits_are_accepted_at_every_boundary(
    weather_settings: None, load: int, month: int
) -> None:
    client, operator = verified_admin()
    url = reverse("admin:workspace_settings")
    seen = form_fields(client.get(url).content, WEATHER_SAVE)
    assert client.post(url, save_weather_form(seen, (load, month))).status_code == 302
    assert weather_limits() == (load, month)

    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits

    set_weather_history_limits(
        Platform(operator), 2500, 500, 10000, expected=(load, min(500, month), month)
    )
    assert weather_limits() == WEATHER_DEFAULTS
    set_weather_history_limits(
        Platform(operator), load, min(500, month), month, expected=(2500, 500, 10000)
    )
    assert weather_limits() == (load, month)
    assert december_calls() == 9_600
    with connection.cursor() as cursor:
        cursor.execute(WRITE_WEATHER_LIMITS, WEATHER_DEFAULTS)
        cursor.execute(WRITE_WEATHER_LIMITS, (load, month))
        assert cursor.rowcount == 1
    assert weather_limits() == (load, month)


@pytest.mark.parametrize(
    ("load", "month", "field", "error"),
    [
        (0, 10_000, "calls_per_point_entry", "min_value"),
        (2_500, -1, "calls_per_month", "min_value"),
        (0.5, 10_000, "calls_per_point_entry", "invalid"),
        (2_500, 10_000.5, "calls_per_month", "invalid"),
        (2_500, 1_000_001, "calls_per_month", "max_value"),
        (10_001, 10_000, "calls_per_point_entry", "max_value"),
        (2_500, 2_499, "calls_per_point_entry", "max_value"),
    ],
)
def test_invalid_weather_limits_do_not_change_saved_settings_or_usage(
    weather_settings: None, load: int | float, month: int | float, field: str, error: str
) -> None:
    client, operator = verified_admin()
    url = reverse("admin:workspace_settings")
    seen = form_fields(client.get(url).content, WEATHER_SAVE)
    response = client.post(url, save_weather_form(seen, (str(load), str(month))))
    assert response.status_code == 400
    assert response.context["weather_history_form"].errors.as_data()[field][0].code == error
    assert weather_limits() == WEATHER_DEFAULTS

    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits

    with pytest.raises(ValidationError):
        set_weather_history_limits(
            Platform(operator),
            cast("int", load),
            500,
            cast("int", month),
            expected=(2500, 500, 10000),
        )
    if isinstance(load, int) and isinstance(month, int):
        with (
            pytest.raises(IntegrityError) as rejected,
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(WRITE_WEATHER_LIMITS, (load, month))
        assert getattr(rejected.value.__cause__, "sqlstate", None) == "23514"
    assert weather_limits() == WEATHER_DEFAULTS
    assert december_calls() == 9_600
    assert not LogEntry.objects.exists()


@pytest.mark.parametrize(("action", "status"), [("reject", "rejected"), ("suspend", "suspended")])
def test_review_decisions_are_csrf_and_revision_protected(action: str, status: str) -> None:
    system = make_system(approved=action == "suspend")
    system.region.refresh_from_db()
    initial_status = system.region.status
    client, _ = verified_admin()
    url = reverse("admin:workspace_decision", args=(system.region.pk,))
    assert client.get(url).status_code == 405
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies
    assert csrf.post(url, decision_input(system.region, action)).status_code == 403
    for data in (
        decision_input(system.region, action, expected_revision=999),
        decision_input(
            system.region,
            action,
            expected_status="approved" if initial_status == "pending" else "pending",
        ),
        {"action": "invalid"},
    ):
        assert client.post(url, data).status_code == 302
        system.region.refresh_from_db()
        assert system.region.status == initial_status
    assert client.post(url, decision_input(system.region, action)).status_code == 302
    system.region.refresh_from_db()
    assert system.region.status == status
    assert AuditEvent.objects.filter(region=system.region, action=f"region_{status}").count() == 1
    system.region.deleted_at = timezone.now()
    system.region.save(update_fields=("deleted_at",))
    assert client.post(url, {}).status_code == 404


@pytest.mark.parametrize("approve", [True, False])
def test_location_review_uses_shared_operation_and_is_scoped_to_the_plant(approve: bool) -> None:
    system = make_system(approved=True)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
        reason="Correct pin",
    )
    client, _ = verified_admin()
    context = review_context(system.region.pk)
    assert context["location_changes"][0]["reason"] == "Correct pin"
    assert context["location_changes"][0]["requested_by"] == "member"
    overview = overview_context()
    assert len(overview["location_change_plants"]) == 1
    assert overview["location_change_plants"][0]["review_url"] == reverse(
        "admin:workspace_plant", args=(system.region.pk,)
    )
    url = reverse("admin:workspace_decision", args=(system.region.pk,))
    action = "approve_location" if approve else "reject_location"
    assert (
        client.post(
            url, decision_input(system.region, action, location_change_id=999999)
        ).status_code
        == 302
    )
    change.refresh_from_db()
    assert change.status == "pending"
    assert (
        client.post(
            url, decision_input(system.region, action, location_change_id=change.pk)
        ).status_code
        == 302
    )
    change.refresh_from_db()
    system.region.refresh_from_db()
    assert change.status == ("approved" if approve else "rejected")
    assert system.region.latitude == (41 if approve else 40)
    assert system.region.approved_binding_id is None
    assert review_context(system.region.pk)["location_changes"] == []
    assert "Location change" in review_context(system.region.pk)["recent_activity"][0].label


def test_operations_show_safe_recent_records_and_recorded_dispatch_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answering_broker(monkeypatch)
    system = with_provider_site(make_system(approved=True))
    now = timezone.now()
    DispatcherStatus.objects.create(
        phase="notifications",
        attempted_at=now,
        succeeded_at=now - timedelta(minutes=1),
        last_error="",
    )
    DispatcherStatus.objects.create(
        phase="outage_detection",
        attempted_at=now,
        last_error="RuntimeError",
        published=2,
    )
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member,
        region=system.region,
        enabled=True,
        effective_from=now,
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=now,
        preparation_deadline=now + PREPARATION_GRACE,
        available_at=now,
        status="uncertain",
        attempts=1,
    )
    freeze(delivery, ["customer@example.com"])
    context = operations_context()
    assert context["collections"][0]["plant_name"] == "Site"
    assert context["deliveries"][0]["id"] == delivery.pk
    assert context["deliveries"][0]["status"] == "uncertain"
    assert context["deliveries"][0].get("recipient_count") == 1
    phases = {phase["label"]: phase for phase in context["dispatch_phases"]}
    assert phases["Notifications"]["state_label"] == "Running"
    assert phases["Collection"]["state_label"] == "Needs attention"
    assert phases["Outage detection"]["state_label"] == "Needs attention"
    assert context["health"].counts["failed_notifications"] == 1
    assert context["health_summary"].checks
    system.region.deleted_at = now
    system.region.save(update_fields=("deleted_at",))
    assert operations_context()["collections"] == []
    assert operations_context()["deliveries"] == []


def test_current_authorization_is_required_before_the_approval_button_is_enabled() -> None:
    system = admin_system()
    system.binding.validated_at = timezone.now()
    system.binding.validated_credential_revision = system.account.credential_revision
    system.binding.save(update_fields=("validated_at", "validated_credential_revision"))
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    assert client.get(url).context["can_approve"] is True
    system.account.authorized_at = None
    system.account.save(update_fields=("authorized_at",))
    assert client.get(url).context["can_approve"] is False
    system.account.authorized_at = timezone.now()
    system.account.save(update_fields=("authorized_at",))
    system.binding.installation_date = None
    system.binding.save(update_fields=("installation_date",))
    assert client.get(url).context["can_approve"] is False


def test_recent_work_uses_the_plant_name_with_a_location_fallback() -> None:
    system = with_provider_site(make_system(approved=True))
    now = timezone.now()
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member, region=system.region, effective_from=now
    )
    NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=system.region.revision,
        scheduled_for=now,
        preparation_deadline=now + PREPARATION_GRACE,
        available_at=now,
    )
    context = recent_work_context()
    assert context["collections"][0]["plant_name"] == system.region.name
    assert context["deliveries"][0]["plant_name"] == system.region.name
    Plant.objects.create(region=system.region, name="Named solar plant")
    for context in (recent_work_context(), recent_work_context(system.region.pk, limit=5)):
        assert context["collections"][0]["plant_name"] == "Named solar plant"
        assert context["deliveries"][0]["plant_name"] == "Named solar plant"


def test_workspace_logout_returns_to_shared_sign_in_and_requires_csrf() -> None:
    client, _ = verified_admin()
    url = reverse("admin:logout")
    assert client.get(url).status_code == 405
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies
    assert csrf.post(url).status_code == 403
    response = client.post(url)
    assert response.status_code == 302
    assert response.headers["Location"] == "/app/"
    assert client.get("/admin/").status_code == 302


@pytest.mark.parametrize("mode", ["existing", "new"])
def test_only_new_provider_accounts_require_a_daily_limit(mode: str) -> None:
    system = admin_system()
    client, _ = verified_admin()
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        setup_input(
            system,
            account_mode=mode,
            daily_quota="",
            external_account_id="New account",
            api_key="synthetic-key",
            authorization_reference="Authorized use",
        ),
    )
    assert response.status_code == (302 if mode == "existing" else 400)


def test_overview_keeps_the_oldest_pending_review_visible() -> None:
    system = make_system()
    for index in range(7):
        Region.objects.create(
            tenant=system.tenant,
            name=f"Later plant {index}",
            latitude=39.9 + index / 100,
            longitude=32.8,
            timezone="Europe/Istanbul",
        )
    queue = overview_context()["review_plants"]
    assert len(queue) == 6
    assert queue[0].id == system.region.pk
    assert [item.name for item in queue[1:]] == [f"Later plant {index}" for index in range(5)]


@pytest.mark.parametrize(("approved", "action"), [(False, "suspend"), (True, "reject")])
def test_review_rejects_a_decision_outside_the_visible_workflow(
    approved: bool, action: str
) -> None:
    system = make_system(approved=approved)
    system.region.refresh_from_db()
    initial_status = system.region.status
    initial_events = AuditEvent.objects.count()
    client, _ = verified_admin()
    response = client.post(
        reverse("admin:workspace_decision", args=(system.region.pk,)),
        decision_input(system.region, action),
    )
    assert response.status_code == 302
    system.region.refresh_from_db()
    assert system.region.status == initial_status
    assert AuditEvent.objects.count() == initial_events


@pytest.mark.parametrize("value", ["0", "11", "invalid"])
def test_invalid_new_account_quota_has_one_specific_validation_error(value: str) -> None:
    system = admin_system()
    client, _ = verified_admin()
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        setup_input(
            system,
            account_mode="new",
            daily_quota=value,
            external_account_id="New account",
            api_key="synthetic-key",
            authorization_reference="Authorized use",
        ),
    )
    assert response.status_code == 400
    assert len(response.context["setup_form"].errors["daily_quota"]) == 1
    assert "required" not in response.context["setup_form"].errors["daily_quota"][0].lower()


def test_approved_plant_with_an_unvalidated_key_has_no_unavailable_approval_instruction() -> None:
    system = with_provider_site(make_system(approved=True))
    system.account.credential_revision += 1
    system.account.save(update_fields=("credential_revision",))
    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_plant", args=(system.region.pk,)))
    assert response.status_code == 200
    assert response.context["can_approve"] is False
    assert b'<span class="badge badge--approved">Approved</span>' in response.content
    assert b"to enable approval" not in response.content
    assert b">Approve plant</button>" not in response.content


def test_console_links_open_the_account_route_and_no_customer_workspace_route() -> None:
    client, _ = verified_admin()
    response = client.get(reverse("admin:workspace_settings"))
    assert response.status_code == 200
    assert response.content.count(b'href="/app/account/"') == 2
    assert b'href="/app/w/"' not in response.content
    assert b"/app/?" not in response.content


def test_location_review_shows_the_distance_of_the_move() -> None:
    system = make_system(approved=True)
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
    )
    [change] = review_context(system.region.pk)["location_changes"]
    assert change["distance_km"] == pytest.approx(139.7, abs=0.1)
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content
    assert b"139.7 km" in page
    assert b"Requested time zone" not in page


def test_a_location_review_within_the_same_zone_states_no_time_zone_change() -> None:
    system = make_system(approved=True)
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=40,
        longitude=29.001,
    )
    [change] = review_context(system.region.pk)["location_changes"]
    assert change["distance_km"] == pytest.approx(0.085, abs=0.001)
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content
    assert b"The time zone changes" not in page


def test_setup_page_shows_the_values_approval_activates_and_marks_a_waiting_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    PlantSubmission.objects.create(
        production_start=plant_today(),
        plant=plant,
        submitted_by=system.member,
        measurement_basis="ac_generation",
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    page = client.get(url).content
    assert b'<td data-label="Panel capacity (MWp)">130</td>' in page
    assert b"Inverter output" not in page
    assert b'<span class="badge">In review</span>' not in page
    set_review_status(Region.objects.get(pk=system.region.pk), RegionStatus.PENDING)
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name=plant.name,
            measurement_basis="ac_generation",
        ),
    )
    page = client.get(url).content
    assert b"<dt>Meter point</dt><dd>Inverter output</dd>" in page
    assert b'<td data-label="Panel capacity (MWp)">130</td>' in page
    assert b'<span class="badge">In review</span>' in page


def test_setup_page_says_when_a_damaged_plant_has_no_declaration() -> None:
    system = make_system()
    plant_without_declaration(system, system.region, "Bare plant")
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_plant", args=(system.region.pk,))).content
    assert b"<h1>Bare plant</h1>" in page
    assert b"<h3>Technical details</h3>" in page
    assert b"No saved technical details or customer submission." in page
    assert b'<span class="badge">In review</span>' not in page


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ((0.0074, 0.0), (-0.0074, 180.0)),
        ((45.0, 10.0), (-45.0, -170.0)),
        ((90.0, 0.0), (-90.0, 0.0)),
    ],
)
def test_a_move_to_the_antipode_is_half_the_circumference(
    start: tuple[float, float], end: tuple[float, float]
) -> None:
    assert distance_km(start, end) == pytest.approx(math.pi * MEAN_EARTH_RADIUS_KM)


@pytest.mark.parametrize(
    ("language", "label", "empty", "one"),
    [("en", "Support visits", "None", "1 visit"), ("tr", "Destek ziyaretleri", "Yok", "1 ziyaret")],
)
def test_a_console_workspace_links_to_its_visit_record(
    language: str,
    label: str,
    empty: str,
    one: str,
) -> None:
    tenant = make_system().tenant
    client, _ = verified_admin()
    workspace = f"/admin/workspaces/{tenant.pk}/"
    initial = client.get(workspace, headers={"Accept-Language": language})
    assert label.encode() in initial.content
    assert empty.encode() in initial.content
    assert client.post(workspace + "open/", {"reason": "Ticket 12"}).status_code == 303
    page = client.get(workspace, headers={"Accept-Language": language})
    assert label.encode() in page.content
    assert f'/admin/accounts/supportvisit/?tenant_id={tenant.pk}"'.encode() in page.content
    assert one.encode() in page.content


ACTIVITY = {
    "en": [
        ("EPIAS disconnected", "Plant code changed", "member"),
        (
            "Technical details revision created",
            "Provider connection, Inverter capacity (MW AC)",
            "member",
        ),
        ("Technical details revision created", "", "member"),
        ("EPIAS disconnected", "", "Automatic"),
    ],
    "tr": [
        (
            "EP\u0130A\u015e ba\u011flant\u0131s\u0131 kesildi",
            "Santral kodu de\u011fi\u015ftirildi",
            "member",
        ),
        (
            "Teknik bilgilerin yeni revizyonu olu\u015fturuldu",
            "Sa\u011flay\u0131c\u0131 ba\u011flant\u0131s\u0131, "
            "\u0130nverter g\u00fcc\u00fc (MW AC)",
            "member",
        ),
        ("Teknik bilgilerin yeni revizyonu olu\u015fturuldu", "", "member"),
        ("EP\u0130A\u015e ba\u011flant\u0131s\u0131 kesildi", "", "Otomatik"),
    ],
}


def plant_history(plant: Plant, system: Any) -> None:
    from pyracast.plants.models import PlantEvent

    connection = {"provider_plant_id": 7, "eic": "40X0000000000001", "revision": 1}
    rows = [
        (
            system.member,
            "epias_disconnected",
            {**connection, "origin": "workspace", "cause": "plant_code_changed"},
        ),
        (
            None,
            "calibration_scheduled",
            {"calibration_id": 1, "observation_id_cutoff": 1, "origin": "automatic"},
        ),
        (
            system.member,
            "configuration_created",
            {
                "configuration_id": plant.current_configuration_id,
                "changed_fields": ["binding", "inverter_capacity_mw"],
            },
        ),
        (
            system.member,
            "configuration_created",
            {"configuration_id": plant.current_configuration_id},
        ),
        (None, "epias_disconnected", {**connection, "origin": "system"}),
    ]
    later = timezone.now() + timedelta(days=1)
    for index, (actor, action, details) in enumerate(rows):
        event = PlantEvent.objects.create(plant=plant, actor=actor, action=action, details=details)
        PlantEvent.objects.filter(pk=event.pk).update(created_at=later - timedelta(minutes=index))


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_plant_page_lists_plant_and_audit_events_newest_first_without_automatic_calibration(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, plant = make_plant(monkeypatch)
    plant_history(plant, system)

    audit = AuditEvent.objects.filter(region=system.region).latest("created_at", "pk")

    with translation.override(language):
        activity = recent_activity_context(system.region.pk, limit=5)
        audit_label = str(AuditAction(audit.action).label)

    assert [(row.label, row.detail, row.who) for row in activity[:4]] == ACTIVITY[language]
    assert len(activity) == 5
    assert (activity[4].label, activity[4].created_at) == (audit_label, audit.created_at)
    page = verified_admin()[0].get(reverse("admin:workspace_plant", args=(system.region.pk,)))
    assert "Provider connection, Inverter capacity (MW AC)" in page.content.decode()


def test_the_records_list_shows_the_changed_fields_of_a_configuration_event() -> None:
    from pyracast.plants.events import CONSOLE_PLANT_EVENT_DETAILS
    from pyracast.plants.models import PlantEventAction

    assert "changed_fields" in CONSOLE_PLANT_EVENT_DETAILS[PlantEventAction.CONFIGURATION_CREATED]
