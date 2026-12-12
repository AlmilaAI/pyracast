import re
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from pyracast.accounts.authorization import Member, Platform
from pyracast.connections.contracts import ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.secrets import decrypt_api_key, encrypt_secret
from pyracast.connections.setup import SetupOutcome, save_provider_setup
from pyracast.errors import ConflictError, ErrorCode
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantCapacityRow, PlantConfiguration
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import plant_review
from pyracast.platform_admin.forms import BindingActionForm, ProviderSetupForm
from pyracast.provider_retry import retryable_status
from pyracast.providers import SolcastProvider
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import correct_location
from pyracast.regions.review import SETUP_CHANGED
from tests.support.admin_setup import (
    VALIDATION_FAILURES,
    admin_system,
    form_fields,
    plant_without_declaration,
    review_fields,
    setup_input,
    setup_url,
    submitted_plant,
)
from tests.support.api import verified_admin
from tests.support.domain import NOW, FakeAdapter, System, make_system, plant_today
from tests.support.providers import replace_key

pytestmark = pytest.mark.django_db(transaction=True)


def action_input(system: System, action: str, **changes: object) -> dict[str, object]:
    return {
        "action": action,
        "expected_revision": system.region.revision,
        "binding_id": system.binding.pk,
        "credential_revision": system.account.credential_revision,
        **review_fields(system),
        **changes,
    }


def save_setup(form: ProviderSetupForm, system: System) -> SetupOutcome:
    return save_provider_setup(
        system.admin,
        system.region.pk,
        expected_revision=form.cleaned_data["expected_revision"],
        expected_binding_id=form.cleaned_data["expected_binding_id"],
        account=form.account(),
        binding=form.binding(),
    )


def visible_text(html: str) -> str:
    return re.sub(r"<[^>]*>", "", html)


def test_admin_can_review_configure_validate_and_approve_without_exposing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = admin_system()
    plant = submitted_plant(system)
    client, _ = verified_admin()
    original_account_id = system.account.pk
    original_ciphertext = system.account.encrypted_api_key
    response = client.get(setup_url(system))
    assert response.status_code == 200
    assert b"Customer solar park" in response.content
    assert b"4.2" in response.content
    assert b"Solcast setup for this plant" in response.content
    assert b"shared key and quota" in response.content
    assert b"shared by every plant using that account" in response.content
    assert system.account.encrypted_api_key.encode() not in response.content
    listing = client.get("/admin/regions/region/")
    assert setup_url(system).encode() in listing.content
    detail = client.get(f"/admin/regions/region/{system.region.pk}/change/")
    assert b"Review and set up provider" in detail.content
    key = "test-only-provider-key"
    response = client.post(
        setup_url(system),
        setup_input(
            system,
            account_mode="new",
            existing_account="",
            external_account_id="New-owner",
            api_key=key,
            authorization_reference="Authorized service use",
        ),
    )
    assert response.status_code == 302
    assert not RequestAttempt.objects.exists()
    system.region.refresh_from_db()
    system.binding = SiteBinding.objects.get(
        region=system.region, region_revision=system.region.revision
    )
    system.account = system.binding.provider_account
    assert system.account.provider == "solcast"
    assert system.account.external_account_id == "new-owner"
    assert system.account.encrypted_api_key.startswith("encrypted:v1:")
    assert key not in system.account.encrypted_api_key
    assert (
        ProviderAccount.objects.get(pk=original_account_id).encrypted_api_key == original_ciphertext
    )
    page = client.get(setup_url(system))
    assert key.encode() not in page.content
    assert system.account.encrypted_api_key.encode() not in page.content
    assert page.context["can_approve"] is False
    assert client.post(setup_url(system), action_input(system, "approve")).status_code == 400
    monkeypatch.setattr(
        "pyracast.platform_admin.plant_review.adapter_for", lambda binding: FakeAdapter()
    )
    assert client.post(setup_url(system), action_input(system, "validate")).status_code == 302
    assert RequestAttempt.objects.get().outcome == "succeeded"
    assert client.get(setup_url(system)).context["can_approve"] is True
    assert client.post(setup_url(system), action_input(system, "approve")).status_code == 302
    system.region.refresh_from_db()
    plant.refresh_from_db()
    assert system.region.status == "approved"
    assert plant.current_configuration is not None
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 4.2
    assert CollectionJob.objects.filter(binding=system.binding, endpoint="forecasts").count() == 1
    assert AuditEvent.objects.filter(region=system.region, action="region_approved").count() == 1


@pytest.mark.parametrize("identity", ["anonymous", "member", "staff", "unverified_admin"])
def test_setup_requires_superuser_and_mfa(identity: str) -> None:
    system = admin_system()
    client = Client()
    if identity != "anonymous":
        user = User.objects.create_user(
            username=f"setup-{identity}",
            is_staff=identity in {"staff", "unverified_admin"},
            is_superuser=identity == "unverified_admin",
        )
        client.force_login(user)
    for method in (client.get, client.post):
        assert method(setup_url(system)).status_code == 302
    assert SiteBinding.objects.count() == 1


def test_setup_csrf_deleted_regions_and_missing_binding_states() -> None:
    system = admin_system()
    client, _ = verified_admin()
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = client.cookies
    assert csrf_client.post(setup_url(system), setup_input(system)).status_code == 403
    region = Region.objects.create(
        tenant=system.tenant, name="Empty", latitude=41, longitude=30, timezone="Europe/Istanbul"
    )
    response = client.get(reverse("admin:workspace_plant", args=(region.pk,)))
    assert response.status_code == 200
    assert b"No plant has been submitted" in response.content
    assert (
        b'<span class="step-state">To do</span>'
        b'<span class="step-name">Plant sent for approval</span>' in response.content
    )
    assert b'value="approve"' not in response.content
    assert b'id="provider-title"' not in response.content
    plant_without_declaration(system, region, "Legacy plant")
    response = client.get(reverse("admin:workspace_plant", args=(region.pk,)))
    assert b"No saved technical details or customer submission" in response.content
    system.region.deleted_at = timezone.now()
    system.region.save(update_fields=("deleted_at",))
    assert client.get(setup_url(system)).status_code == 404


def test_provider_setup_requires_a_private_key_and_offers_no_environment_reference() -> None:
    system = admin_system()
    fixture_account = ProviderAccount.objects.create(
        provider="fixture", external_account_id="fixture-only-account"
    )
    client, _ = verified_admin()
    page = client.get(setup_url(system))
    assert page.status_code == 200
    assert b'name="secret_reference"' not in page.content
    assert b"fixture-only-account" not in page.content
    forged = client.post(
        setup_url(system),
        setup_input(
            system, existing_account=f"{fixture_account.pk}:{fixture_account.credential_revision}"
        ),
    )
    assert forged.status_code == 400
    assert "existing_account" in forged.context["setup_form"].errors
    obsolete_reference = "env:SHOULD_NOT_BE_ACCEPTED"
    response = client.post(
        setup_url(system),
        setup_input(
            system,
            account_mode="new",
            existing_account="",
            external_account_id="new-account",
            authorization_reference="Authorized service use",
            secret_reference=obsolete_reference,
            api_key="",
        ),
    )
    assert response.status_code == 400
    assert "api_key" in response.context["setup_form"].errors


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        (
            {"account_mode": "new", "external_account_id": "", "authorization_reference": ""},
            "api_key",
        ),
        ({"existing_account": ""}, "existing_account"),
        ({"capacity_kw": "nan"}, "capacity_kw"),
        ({"capacity_semantics_verified": ""}, "capacity_semantics_verified"),
        ({"account_mode": "invalid"}, "account_mode"),
    ],
)
def test_invalid_setup_preserves_safe_fields_and_never_renders_secrets(
    changes: dict[str, object],
    field: str,
) -> None:
    system = admin_system()
    client, _ = verified_admin()
    response = client.post(setup_url(system), setup_input(system, **changes))
    assert response.status_code == 400
    assert field in response.context["setup_form"].errors
    assert b"never-render-this" not in response.content
    assert ProviderAccount.objects.count() == SiteBinding.objects.count() == 1


def test_a_refused_setup_page_carries_the_hidden_values_of_a_fresh_page() -> None:
    system = admin_system()
    submitted_plant(system)
    client, _ = verified_admin()
    fresh = client.get(setup_url(system))

    refused = client.post(setup_url(system), setup_input(system, capacity_kw="nan"))

    assert refused.status_code == 400
    for action in ("configure", "validate"):
        assert form_fields(refused.content, action) == form_fields(fresh.content, action)


def test_stale_setup_and_action_revisions_are_rejected() -> None:
    system = admin_system()
    client, _ = verified_admin()
    assert (
        client.post(setup_url(system), setup_input(system, expected_revision=999)).status_code
        == 400
    )
    assert (
        client.post(
            setup_url(system), action_input(system, "validate", expected_revision=999)
        ).status_code
        == 400
    )
    assert (
        client.post(
            setup_url(system), action_input(system, "validate", credential_revision=999)
        ).status_code
        == 400
    )
    assert client.post(setup_url(system), action_input(system, "bogus")).status_code == 400
    assert client.post(setup_url(system), {"action": "validate"}).status_code == 400
    assert not RequestAttempt.objects.exists()
    form = ProviderSetupForm(setup_input(system))
    assert form.is_valid(), form.errors
    replace_key(system.admin, system.account.pk, "rotated-key")
    with pytest.raises(ConflictError) as refusal:
        save_setup(form, system)
    assert refusal.value.code == ErrorCode.CONFLICT
    assert refusal.value.messages == [str(SETUP_CHANGED)]
    action = BindingActionForm(action_input(system, "validate"))
    assert action.is_valid()
    stale = Region.objects.get(pk=system.region.pk)
    stale.revision += 1
    with pytest.raises(ConflictError, match="The plant changed after this page opened"):
        action.current_binding(stale)


def test_new_account_duplicate_identity_is_not_silently_reused() -> None:
    system = admin_system()
    client, _ = verified_admin()
    system.account.provider = "solcast"
    system.account.save(update_fields=("provider",))
    original_key = system.account.encrypted_api_key
    response = client.post(
        setup_url(system),
        setup_input(
            system,
            account_mode="new",
            external_account_id=system.account.external_account_id,
            api_key="new-key",
            authorization_reference="Authorized",
        ),
    )
    assert response.status_code == 400
    assert ProviderAccount.objects.count() == 1
    system.account.refresh_from_db()
    assert system.account.encrypted_api_key == original_key


def test_setup_rechecks_selected_account_provider_under_lock() -> None:
    system = admin_system()
    form = ProviderSetupForm(setup_input(system))
    assert form.is_valid(), form.errors
    system.account.provider = "fixture"
    system.account.save(update_fields=("provider",))
    with pytest.raises(ProviderAccount.DoesNotExist):
        save_setup(form, system)
    assert SiteBinding.objects.count() == 1


def test_setup_refuses_when_selected_account_becomes_unavailable_under_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = admin_system()
    client, _ = verified_admin()

    def disable_before_lock(*args: Any, **kwargs: Any) -> SetupOutcome:
        ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)
        return save_provider_setup(*args, **kwargs)

    monkeypatch.setattr(plant_review, "save_provider_setup", disable_before_lock)

    response = client.post(setup_url(system), setup_input(system, site_id="moved-site"))

    assert response.status_code == 400
    assert response.context["setup_form"].non_field_errors() == [
        "The setup could not be applied. "
        "Check the values or reload if the plant or account changed."
    ]
    assert b"The setup could not be applied." in response.content
    assert b"ProviderAccount" not in response.content
    assert b"matching query does not exist" not in response.content
    assert SiteBinding.objects.count() == 1
    assert Region.objects.get(pk=system.region.pk).revision == 1


def test_invalid_new_account_key_is_rejected_without_being_rendered() -> None:
    system = admin_system()
    client, _ = verified_admin()
    invalid_key = "invalid key with spaces"
    response = client.post(
        setup_url(system),
        setup_input(
            system,
            account_mode="new",
            existing_account="",
            external_account_id="new-account",
            authorization_reference="Authorized service use",
            api_key=invalid_key,
        ),
    )
    assert response.status_code == 400
    assert invalid_key.encode() not in response.content
    assert ProviderAccount.objects.count() == 1


def test_validation_failures_and_quota_exhaustion_are_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = admin_system()
    client, _ = verified_admin()

    def fail() -> None:
        assert not connection.in_atomic_block
        raise ProviderError("secret-must-not-be-rendered")

    monkeypatch.setattr(
        "pyracast.platform_admin.plant_review.adapter_for", lambda binding: FakeAdapter(fail)
    )
    response = client.post(setup_url(system), action_input(system, "validate"))
    assert response.status_code == 400
    assert b"Connection validation failed" in response.content
    assert b"secret-must-not-be-rendered" not in response.content
    assert RequestAttempt.objects.get().outcome == "failed"
    system.account.daily_quota = 1
    system.account.save(update_fields=("daily_quota",))
    response = client.post(setup_url(system), action_input(system, "validate"))
    assert response.status_code == 400
    assert b"request budget is unavailable" in response.content
    assert RequestAttempt.objects.count() == 1


@pytest.mark.parametrize(("code", "status", "message"), VALIDATION_FAILURES)
def test_failed_validation_shows_its_cause_once_and_logs_one_line(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    code: str,
    status: int | None,
    message: str,
) -> None:
    system = admin_system()
    client, _ = verified_admin()

    retryable = status is None or retryable_status(status)

    def fail() -> None:
        raise ProviderError(code, retryable=retryable, status_code=status)

    monkeypatch.setattr(
        "pyracast.platform_admin.plant_review.adapter_for", lambda binding: FakeAdapter(fail)
    )
    response = client.post(setup_url(system), action_input(system, "validate"))

    assert response.status_code == 400
    html = response.content.decode()
    assert html.count(escape(message)) == 1
    assert "__all__" not in html
    assert [
        record.getMessage()
        for record in pyracast_logs.records
        if record.name == "pyracast.forecasts.validation"
    ] == [
        f"provider_validation_failed provider=solcast binding_id={system.binding.pk} "
        f"error_code={code} status_code={status}"
    ]
    assert RequestAttempt.objects.get().outcome == "failed"
    system.binding.refresh_from_db()
    system.account.refresh_from_db()
    transient = code == "provider_request_failed" and retryable
    assert system.binding.health == ("unknown" if transient else "error")
    assert (system.account.authentication_failed_revision is not None) is (status == 401)
    assert (system.account.request_blocked_until is not None) is (status == 429)


def test_a_site_the_key_cannot_see_is_reported_as_such_without_the_provider_body(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    system = admin_system()
    client, _ = verified_admin()
    body = '{"response_status":{"error_code":"NotFound","message":"Location is not accessible"}}'

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text=body)

    monkeypatch.setattr(
        "pyracast.platform_admin.plant_review.adapter_for",
        lambda binding: SolcastProvider(httpx.MockTransport(handle)),
    )
    response = client.post(setup_url(system), action_input(system, "validate"))

    assert response.status_code == 400
    html = response.content.decode()
    assert "The provider found no site with this resource ID for this API key." in html
    assert "Location is not accessible" not in html + pyracast_logs.text
    assert "original-fixture-key" not in pyracast_logs.text
    assert f"binding_id={system.binding.pk} error_code=provider_request_failed status_code=404" in (
        pyracast_logs.text
    )


def test_stale_action_fields_ask_for_a_reload_without_naming_form_keys() -> None:
    system = admin_system()
    client, _ = verified_admin()
    url = setup_url(system)

    response = client.post(url, {"action": "validate"})

    assert response.status_code == 400
    html = response.content.decode()
    assert html.count(f'<li>This field is required. <a href="{url}">Reload this page</a></li>') == 1
    for key in ("__all__", "expected_revision", "binding_id", "credential_revision"):
        assert key not in visible_text(html)
    assert not RequestAttempt.objects.exists()


@pytest.mark.parametrize("action", ["validate", "approve"])
def test_key_replaced_after_form_check_refuses_the_old_action(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = admin_system()
    submitted_plant(system)
    client, _ = verified_admin()
    url = setup_url(system)
    post = action_input(system, action)
    load_binding = BindingActionForm.current_binding

    def rotate(form: BindingActionForm, region: Region) -> SiteBinding | None:
        binding = load_binding(form, region)
        assert binding is not None
        ProviderAccount.objects.filter(pk=system.account.pk).update(credential_revision=2)
        SiteBinding.objects.filter(pk=binding.pk).update(
            validated_credential_revision=2, validated_at=NOW
        )
        return binding

    monkeypatch.setattr(BindingActionForm, "current_binding", rotate)

    response = client.post(url, post)

    assert response.status_code == 400
    html = response.content.decode()
    assert str(SETUP_CHANGED) in html
    assert f'<a href="{url}">Reload plant</a>' in html
    assert not RequestAttempt.objects.exists()
    assert not CollectionJob.objects.exists()


def test_a_missing_recovery_confirmation_is_named_by_its_label() -> None:
    system = admin_system()
    until = timezone.now() + timedelta(hours=1)
    system.account.request_blocked_until = until
    system.account.save(update_fields=("request_blocked_until",))
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_provider_account_delay", args=(system.account.pk,)),
        {"expected_revision": 1, "expected_blocked_until": until.isoformat()},
    )

    assert response.status_code == 400
    html = response.content.decode()
    assert (
        '<a href="#id_provider_recovered">The provider has confirmed that this account can '
        "make requests again: This field is required.</a>"
    ) in html
    assert "provider_recovered" not in visible_text(html)


@pytest.mark.parametrize("authentication_failure", [True, False])
def test_admin_connection_admission_explains_credential_or_rate_limit_action(
    monkeypatch: pytest.MonkeyPatch, authentication_failure: bool
) -> None:
    system = admin_system()
    client, _ = verified_admin()
    system.account.authorized_at = timezone.now()
    if authentication_failure:
        system.account.authentication_failed_revision = system.account.credential_revision
    else:
        system.account.request_blocked_until = timezone.now() + timedelta(hours=1)
    system.account.save()
    monkeypatch.setattr(
        "pyracast.platform_admin.plant_review.adapter_for", lambda binding: FakeAdapter()
    )
    response = client.post(setup_url(system), action_input(system, "validate"))
    assert response.status_code == 400
    assert (
        b"Update the private API key"
        if authentication_failure
        else b"provider is limiting requests"
    ) in response.content
    assert not RequestAttempt.objects.exists()
    assert system.account.encrypted_api_key.encode() not in response.content


def test_duplicate_setup_post_does_not_replace_the_binding_at_the_new_location() -> None:
    system = admin_system()
    client, _ = verified_admin()
    region = system.region
    correct_location(
        Platform(system.admin),
        region.pk,
        expected_revision=region.revision,
        latitude=41,
        longitude=30,
    )
    region.refresh_from_db()
    path = setup_url(system)
    data = setup_input(system, expected_binding_id="")
    assert client.post(path, data).status_code == 302
    binding = SiteBinding.objects.get(region=region, region_revision=2)
    assert client.post(path, data).status_code == 400
    region.refresh_from_db()
    assert region.revision == 2
    assert list(SiteBinding.objects.filter(region=region).order_by("region_revision")) == [
        system.binding,
        binding,
    ]


def approved_admin_system() -> tuple[System, list[int]]:
    from pyracast.plants.operations import create_plant

    system = make_system(approved=True)
    system.account.provider = "solcast"
    system.account.encrypted_api_key = encrypt_secret("original-fixture-key")
    system.account.save(update_fields=("provider", "encrypted_api_key"))
    system.binding.installation_date = date(2020, 1, 1)
    system.binding.settings_verification_reference = "Verified synthetic site settings"
    system.binding.save(update_fields=("installation_date", "settings_verification_reference"))
    create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(1, 1),
    )
    Plant.objects.update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=system.member,
        next_calibration_check_at=NOW,
    )
    return system, list(PlantConfiguration.objects.order_by("pk").values_list("pk", flat=True))


def unchanged_setup_input(system: System, **changes: object) -> dict[str, object]:
    return setup_input(
        system,
        site_id="site",
        capacity_kw=1,
        settings_verification_reference="Verified synthetic site settings",
        **changes,
    )


def assert_setup_kept(system: System, configurations: list[int]) -> None:
    system.region.refresh_from_db()
    assert (system.region.revision, system.region.status, system.region.approved_binding_id) == (
        1,
        "approved",
        system.binding.pk,
    )
    assert list(SiteBinding.objects.values_list("pk", flat=True)) == [system.binding.pk]
    assert (
        list(PlantConfiguration.objects.order_by("pk").values_list("pk", flat=True))
        == configurations
    )
    plant = Plant.objects.get()
    assert (
        plant.current_configuration_id,
        plant.automatic_calibration_enabled,
        plant.automatic_calibration_enabled_by_id,
        plant.next_calibration_check_at,
    ) == (configurations[-1], True, system.member.pk, NOW)
    assert not AuditEvent.objects.filter(action="binding_configured", revision=2).exists()


def test_identical_setup_save_changes_nothing() -> None:
    system, configurations = approved_admin_system()
    client, _ = verified_admin()
    response = client.post(setup_url(system), unchanged_setup_input(system), follow=True)
    assert response.status_code == 200
    assert b"Nothing changed." in response.content
    assert_setup_kept(system, configurations)
    system.account.refresh_from_db()
    assert system.account.credential_revision == 1


def test_replacing_the_key_on_the_account_page_keeps_the_plant_setup_and_approval() -> None:
    system, configurations = approved_admin_system()
    client, actor = verified_admin()
    response = client.post(
        reverse("admin:workspace_provider_account_key", args=(system.account.pk,)),
        {
            "expected_revision": 1,
            "api_key": "replacement-key",
            "confirm_replacement": "on",
        },
        follow=True,
    )
    assert response.status_code == 200
    assert b"API key replaced." in response.content
    assert_setup_kept(system, configurations)
    system.account.refresh_from_db()
    assert system.account.credential_revision == 2
    assert decrypt_api_key(system.account.encrypted_api_key) == "replacement-key"
    rotated = AuditEvent.objects.get(action="provider_secret_rotated")
    assert (rotated.actor_id, rotated.provider_account_id) == (actor.pk, system.account.pk)
