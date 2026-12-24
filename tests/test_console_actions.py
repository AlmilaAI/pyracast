import json
from datetime import timedelta
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import (
    Language,
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.epias import EpiasClient
from pyracast.forecasts.models import HistoricalReferenceImport, RequestAttempt
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.market_priority import DIRECTORY
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    PlantCodeProposal,
)
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.notifications.models import NotificationSettings
from pyracast.plants.models import Plant
from pyracast.providers import SolcastProvider
from pyracast.regions.models import (
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import request_location_change
from tests.support.admin_setup import (
    admin_system,
    form_fields,
    review_fields,
    setup_input,
    submitted_plant,
)
from tests.support.api import verified_admin
from tests.support.domain import NOW, FakeAdapter, ProviderSystem
from tests.support.historical_reference_import import system_for_import
from tests.support.market_directory import check_proposal
from tests.support.metering import PROVIDER_PLANT, FixtureClient
from tests.support.metering_settlement import link_settlement
from tests.support.plant_operations import make_plant
from tests.support.retrospective import DAY, retrospective_plant

pytestmark = pytest.mark.django_db(transaction=True)


def plant_url(region: Region) -> str:
    return reverse("admin:workspace_plant", args=(region.pk,))


def test_starting_a_past_day_calculation_stores_it_and_returns_to_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = reverse("admin:workspace_retrospective", args=(system.region.pk,))
    client, actor = verified_admin()
    form = client.get(url).context["form"]
    response = client.post(
        url,
        {
            "first_day": str(DAY),
            "last_day": str(DAY),
            "expected_facts": facts.pk,
            "expected_capacity": form["expected_capacity"].value(),
        },
    )
    saved = RetrospectiveRequest.objects.get()
    assert (saved.plant_id, saved.facts_id, saved.actor_id, saved.units.count()) == (
        facts.plant_id,
        facts.pk,
        actor.pk,
        1,
    )
    assert response.status_code == 302
    assert response["Location"] == f"{url}?request={saved.pk}"


def binding_action(system: ProviderSystem, action: str, **changes: object) -> dict[str, object]:
    return {
        "action": action,
        "expected_revision": system.region.revision,
        "binding_id": system.binding.pk,
        "credential_revision": system.account.credential_revision,
        **review_fields(system),
        **changes,
    }


def validated(system: ProviderSystem) -> ProviderSystem:
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), timezone.now())
    return system


def test_configuring_a_plant_saves_its_provider_setup_and_returns_to_the_plant() -> None:
    system = admin_system()
    client, _ = verified_admin()

    response = client.post(plant_url(system.region), setup_input(system, site_id="moved-site"))

    assert (response.status_code, response["Location"]) == (302, plant_url(system.region))
    system.region.refresh_from_db()
    current = SiteBinding.objects.get(region=system.region, region_revision=system.region.revision)
    assert current.site_id == "moved-site"


def test_validating_a_plant_spends_one_request_and_returns_to_the_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = admin_system()
    monkeypatch.setattr(SolcastProvider, "validate", lambda self, binding: None)
    client, _ = verified_admin()

    response = client.post(plant_url(system.region), binding_action(system, "validate"))

    assert (response.status_code, response["Location"]) == (302, plant_url(system.region))
    assert RequestAttempt.objects.get().outcome == "succeeded"
    system.binding.refresh_from_db()
    assert system.binding.validated_at is not None


def test_approving_a_plant_records_the_approval_and_returns_to_the_plant() -> None:
    system = validated(admin_system())
    submitted_plant(system)
    client, _ = verified_admin()

    response = client.post(plant_url(system.region), binding_action(system, "approve"))

    assert (response.status_code, response["Location"]) == (
        302,
        f"{plant_url(system.region)}#weather-history",
    )
    system.region.refresh_from_db()
    assert system.region.status == RegionStatus.APPROVED


def test_clearing_a_provider_delay_removes_it_and_returns_to_the_account() -> None:
    system = admin_system()
    blocked_until = timezone.now() + timedelta(hours=2)
    ProviderAccount.objects.filter(pk=system.account.pk).update(request_blocked_until=blocked_until)
    client, _ = verified_admin()
    account_url = reverse("admin:workspace_provider_account", args=(system.account.pk,))

    response = client.post(
        f"{account_url}delay/",
        {
            "expected_revision": system.account.credential_revision,
            "expected_blocked_until": blocked_until.isoformat(),
            "provider_recovered": "on",
        },
    )

    assert (response.status_code, response["Location"]) == (302, account_url)
    assert ProviderAccount.objects.get(pk=system.account.pk).request_blocked_until is None


def test_connecting_and_disconnecting_epias_store_the_connection_and_return_to_the_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    client, _ = verified_admin()
    url = plant_url(system.region)

    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    lookup.outcome = "not_found"
    lookup.looked_up_at = timezone.now()
    lookup.save(update_fields=("outcome", "looked_up_at"))
    connected = client.post(
        url,
        {
            "action": "epias_connect",
            "epias-proposal_id": lookup.pk,
            "epias-provider_plant_id": 7,
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert (connected.status_code, connected["Location"]) == (302, f"{url}#production-data-title")
    pending = client.get(connected["Location"])
    assert b"Checking EIC" in pending.content
    assert b'id="production-data-title" tabindex="-1"' in pending.content
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    check_proposal(lookup.pk, client=cast(EpiasClient, FixtureClient()))
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    confirm = client.post(
        url,
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": lookup.pk,
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert (confirm.status_code, confirm["Location"]) == (302, f"{url}#production-data-title")
    connection = EpiasConnection.objects.get(plant=plant)
    assert connection.enabled
    panel = client.get(url).content.split(b'id="epias-title"', 1)[1].split(b"</section>", 1)[0]
    assert b"<dt>Status</dt>" not in panel
    assert b">Disconnect</button>" in panel

    disconnected = client.post(
        url,
        {
            "action": "epias_disconnect",
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert (disconnected.status_code, disconnected["Location"]) == (302, url)
    assert not EpiasConnection.objects.get(plant=plant).enabled


@pytest.mark.parametrize(
    ("version", "error"),
    [
        ("stale-version", b"The EIC code details changed. Check them before continuing."),
        ("", b"This field is required."),
    ],
)
def test_rejected_production_retry_shows_only_operator_facing_errors(
    monkeypatch: pytest.MonkeyPatch, version: str, error: bytes
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    lookup.outcome = "matched"
    lookup.provider_plant_id = 7
    lookup.save(update_fields=("outcome", "provider_plant_id"))
    client, _ = verified_admin()
    url = plant_url(system.region)
    action = "epias_retry"
    errors = client.post(
        url,
        form_fields(client.get(url).content, action)
        | {"action": action, "epias-expected_version": version},
    )
    assert errors.status_code == 400
    assert b'href="#production-data-title">' in errors.content
    panel = errors.content.split(b'id="production-data-title"', 1)[1].split(b"</section>", 1)[0]
    assert error in panel
    assert b"__all__" not in panel
    assert b"<li>expected_version" not in panel
    lookup.refresh_from_db()
    assert (lookup.outcome, lookup.provider_plant_id, lookup.epias_name) == ("matched", 7, "")


def test_the_overview_names_market_pause_and_production_checks_needing_attention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    lookup.outcome = "not_found"
    lookup.save(update_fields=("outcome",))
    pause_until = timezone.now() + timedelta(minutes=15)
    MarketAccount.objects.update_or_create(pk=1, defaults={"provider_pause_until": pause_until})
    client, _ = verified_admin()

    overview = client.get(reverse("admin:index"))
    assert overview.status_code == 200
    panel = (
        overview.content.split(b'id="market-production-title"', 1)[1]
        .split(b"</section>", 1)[0]
        .decode()
    )
    assert "Market data is temporarily unavailable until" in panel
    assert timezone.localtime(pause_until, ZoneInfo("Europe/Istanbul")).isoformat() in panel
    assert "Needs attention" in panel
    assert f'href="{plant_url(system.region)}#production-data-title">{plant.name}</a>' in panel
    assert "· EIC not found" in strip_tags(panel)
    assert "Production jobs waiting" not in panel
    assert "EIC checks waiting" not in panel


def test_the_overview_counts_production_backlog_without_waits_for_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = link_settlement(monkeypatch)
    jobs = EpiasCollectionJob.objects.filter(connection=connection)
    settlement = jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION).first()
    pending = jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION).first()
    assert settlement is not None
    assert pending is not None
    jobs.exclude(pk__in=(settlement.pk, pending.pk)).update(status=EpiasJobStatus.SUPERSEDED)
    jobs.filter(pk=settlement.pk).update(
        status=EpiasJobStatus.AWAITING_PUBLICATION, last_error=EpiasJobError.UNPUBLISHED_DATA
    )
    client, _ = verified_admin()

    overview = client.get(reverse("admin:index"))
    assert overview.status_code == 200
    assert b"<dt>Production jobs waiting</dt><dd>1</dd>" in overview.content
    assert b"<dt>Production jobs running</dt>" not in overview.content


def decision(region: Region, action: str, **changes: object) -> dict[str, object]:
    return {
        "expected_revision": region.revision,
        "expected_status": region.status,
        "action": action,
        **({"decision_reason": "A review reason."} if action in {"reject", "suspend"} else {}),
        **changes,
    }


@pytest.mark.parametrize(
    ("approved", "action", "status"),
    [(False, "reject", RegionStatus.REJECTED), (True, "suspend", RegionStatus.SUSPENDED)],
)
def test_a_review_decision_changes_the_status_and_returns_to_the_plant(
    monkeypatch: pytest.MonkeyPatch, approved: bool, action: str, status: str
) -> None:
    system = make_plant(monkeypatch)[0] if approved else admin_system()
    system.region.refresh_from_db()
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_decision", args=(system.region.pk,)),
        decision(system.region, action),
    )

    assert (response.status_code, response["Location"]) == (302, plant_url(system.region))
    system.region.refresh_from_db()
    assert system.region.status == status


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("approve_location", LocationChangeStatus.APPROVED),
        ("reject_location", LocationChangeStatus.REJECTED),
    ],
)
def test_a_location_decision_settles_the_request_and_returns_to_the_plant(
    monkeypatch: pytest.MonkeyPatch, action: str, status: str
) -> None:
    system, _ = make_plant(monkeypatch)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=39.6,
        longitude=28.6,
    )
    system.region.refresh_from_db()
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_decision", args=(system.region.pk,)),
        decision(system.region, action, location_change_id=change.pk),
    )

    assert (response.status_code, response["Location"]) == (302, plant_url(system.region))
    assert RegionLocationChangeRequest.objects.get(pk=change.pk).status == status


def site_fields(**changes: object) -> dict[str, object]:
    return {
        "name": "Console plant",
        "latitude": "41.0082",
        "longitude": "28.9784",
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": "1.5",
        "permitted_power_mw": "1.5",
        "production_start": "2025-10-23",
        "licence_choice": "licensed",
        "seller": "self",
        "site_equipment": "none",
        **changes,
    }


def test_editing_plant_details_saves_them_and_returns_to_the_plant() -> None:
    system = admin_system()
    plant = submitted_plant(system)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant_details", args=(system.region.pk,))
    form = client.get(url).context["form"]

    response = client.post(
        url,
        {
            **{name: form[name].value() for name in form.fields},
            "name": "Renamed plant",
            "reason": "",
        },
    )

    assert (response.status_code, response["Location"]) == (302, plant_url(system.region))
    plant.refresh_from_db()
    assert plant.name == "Renamed plant"


def history_file() -> SimpleUploadedFile:
    rows = [{"period_end": "2026-11-07T23:00:00+02:00", "period": "PT30M", "pv_power_rooftop": 0.5}]
    return SimpleUploadedFile(
        "history.json",
        json.dumps({"estimated_actuals": rows}).encode(),
        content_type="application/json",
    )


def test_a_historical_preview_stores_nothing_and_its_save_returns_to_the_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = system_for_import(monkeypatch)
    Plant.objects.create(region=system.region, name="Reference plant")
    client, _ = verified_admin()
    url = reverse("admin:workspace_historical_import", args=(system.region.pk,))

    preview = client.post(url, {"action": "preview", "file": history_file()})
    assert preview.status_code == 200
    assert not HistoricalReferenceImport.objects.exists()

    saved = client.post(
        url,
        {
            "action": "save",
            "file": history_file(),
            "preview_token": preview.context["preview_token"],
            "settings_confirmed": "on",
        },
    )
    assert (saved.status_code, saved["Location"]) == (302, url)
    assert HistoricalReferenceImport.objects.count() == 1


def test_saving_settings_stores_the_limit_and_returns_to_settings() -> None:
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    client, _ = verified_admin()
    url = reverse("admin:workspace_settings")

    response = client.post(url, {"max_recipients": 8, "expected_max_recipients": 5})

    assert (response.status_code, response["Location"]) == (302, url)
    assert NotificationSettings.objects.get().max_recipients == 8


def test_choosing_a_language_stores_it_and_returns_to_the_console_page() -> None:
    client, user = verified_admin()
    page = reverse("admin:workspace_plants")

    response = client.post(reverse("admin:workspace_language"), {"language": "tr", "next": page})

    assert (response.status_code, response["Location"]) == (302, page)
    assert UserLanguagePreference.objects.get(user=user).language == Language.TR


def test_signing_out_ends_the_session_and_opens_the_application() -> None:
    client, _ = verified_admin()

    response = client.post(reverse("admin:logout"))

    assert (response.status_code, response["Location"]) == (302, "/app/")
    assert client.get("/api/session/").json()["user"] is None


def workspace() -> tuple[Tenant, User, User]:
    tenant = Tenant.objects.create(name="Solar workspace")
    owner = User.objects.create_user(username="owner", email="owner@example.com")
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=tenant, user=owner, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=tenant, user=viewer)
    return tenant, owner, viewer


def tenant_url(tenant: Tenant, section: str = "") -> str:
    return reverse("admin:workspace_tenant", args=(tenant.pk,)) + section


def test_creating_a_workspace_stores_it_and_opens_it() -> None:
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_tenant_new"),
        {"name": "New workspace", "administrator_email": "", "language": "en"},
    )

    tenant = Tenant.objects.get(name="New workspace")
    assert (response.status_code, response["Location"]) == (302, tenant_url(tenant))


def test_one_administrator_is_invited_to_two_workspaces_created_on_one_day() -> None:
    client, _ = verified_admin()

    answers = [
        client.post(
            reverse("admin:workspace_tenant_new"),
            {"name": name, "administrator_email": "owner@example.com", "language": "en"},
        )
        for name in ("First workspace", "Second workspace")
    ]

    assert set(WorkspaceInvitation.objects.values_list("tenant__name", "email", "role")) == {
        ("First workspace", "owner@example.com", WorkspaceRole.ADMIN),
        ("Second workspace", "owner@example.com", WorkspaceRole.ADMIN),
    }, strip_tags(answers[1].content.decode())[-1500:]
    assert [answer.status_code for answer in answers] == [302, 302]


def test_renaming_a_workspace_stores_the_name_and_opens_it() -> None:
    tenant, _, _ = workspace()
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_tenant_name", args=(tenant.pk,)),
        {"name": "Renamed workspace", "expected_name": tenant.name},
    )

    assert (response.status_code, response["Location"]) == (302, tenant_url(tenant))
    assert Tenant.objects.get(pk=tenant.pk).name == "Renamed workspace"


def test_changing_the_administrator_stores_the_role_and_opens_the_members() -> None:
    tenant, owner, viewer = workspace()
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_tenant_administrator", args=(tenant.pk,)),
        {"administrator": viewer.pk, "expected_admin_id": owner.pk},
    )

    assert (response.status_code, response["Location"]) == (
        302,
        tenant_url(tenant, "#members-title"),
    )
    assert Membership.objects.get(user=viewer).role == WorkspaceRole.ADMIN


def test_inviting_a_member_stores_the_invitation_and_opens_the_invitations() -> None:
    tenant, _, _ = workspace()
    client, _ = verified_admin()

    response = client.post(
        reverse("admin:workspace_invitation_new", args=(tenant.pk,)),
        {"email": "guest@example.com", "role": WorkspaceRole.VIEWER, "language": "en"},
    )

    assert (response.status_code, response["Location"]) == (
        302,
        tenant_url(tenant, "#invitations-title"),
    )
    assert WorkspaceInvitation.objects.get(tenant=tenant).email == "guest@example.com"


def test_reissuing_and_revoking_an_invitation_store_it_and_open_the_invitations() -> None:
    tenant, _, _ = workspace()
    client, operator = verified_admin()
    invitation = invite_workspace_member(Platform(operator), tenant.pk, "guest@example.com")
    WorkspaceInvitation.objects.update(created_at=timezone.now() - timedelta(minutes=2))
    invitations = tenant_url(tenant, "#invitations-title")

    reissued = client.post(
        reverse("admin:workspace_invitation_reissue", args=(tenant.pk, invitation.pk))
    )
    assert (reissued.status_code, reissued["Location"]) == (302, invitations)
    replacement = WorkspaceInvitation.objects.latest("pk")
    assert replacement.pk != invitation.pk

    revoked = client.post(
        reverse("admin:workspace_invitation_revocation", args=(tenant.pk, replacement.pk))
    )
    assert (revoked.status_code, revoked["Location"]) == (302, invitations)
    replacement.refresh_from_db()
    assert replacement.state_at(timezone.now()) == "revoked"


def test_removing_a_member_deletes_the_membership_and_opens_the_members() -> None:
    tenant, _, viewer = workspace()
    client, _ = verified_admin()

    response = client.post(reverse("admin:workspace_member_removal", args=(tenant.pk, viewer.pk)))

    assert (response.status_code, response["Location"]) == (
        302,
        tenant_url(tenant, "#members-title"),
    )
    assert not Membership.objects.filter(user=viewer).exists()


def test_adding_a_plant_stores_it_and_opens_its_review() -> None:
    tenant, _, _ = workspace()
    client, _ = verified_admin()

    response = client.post(reverse("admin:workspace_plant_new", args=(tenant.pk,)), site_fields())

    region = Region.objects.get(tenant=tenant)
    assert (response.status_code, response["Location"]) == (302, plant_url(region))
    assert Plant.objects.get(region=region).name == "Console plant"


def test_read_pages_answer_without_storing_anything() -> None:
    client, _ = verified_admin()

    pages: list[Any] = [
        client.get(reverse(name))
        for name in (
            "admin:index",
            "admin:workspace_plants",
            "admin:workspace_operations",
            "admin:workspace_settings",
            "admin:workspace_tenants",
            "admin:workspace_confirm",
        )
    ]

    assert [page.status_code for page in pages] == [200] * len(pages)
    assert not Tenant.objects.exists()


def test_weather_history_cannot_be_loaded_by_management_command() -> None:
    with pytest.raises(CommandError, match=r"""Unknown command: ['"]deliver_weather_feed['"]"""):
        call_command("deliver_weather_feed")


@pytest.mark.parametrize(
    ("kind", "running", "expired", "has_target", "message", "links"),
    [
        (DIRECTORY, True, False, True, "Market request running", False),
        (DIRECTORY, False, False, True, "Market request waiting for a worker", False),
        (DIRECTORY, False, True, True, "", False),
        (DIRECTORY, True, False, False, "Market request running", False),
        ("collect_first_kgup", False, False, True, "Market request waiting for a worker", False),
    ],
)
def test_the_overview_identifies_the_current_market_request(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    running: bool,
    expired: bool,
    has_target: bool,
    message: str,
    links: bool,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    expiry = NOW if expired else NOW + timedelta(minutes=1)
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": kind,
            "work_id": lookup.pk if has_target else lookup.pk + 1,
            "reserved_until": None if running else expiry,
            "lease_expires_at": expiry if running else None,
            "lease_token": uuid4() if running else None,
        },
    )
    client, _ = verified_admin()
    page = client.get(reverse("admin:index"))
    panel = (
        page.content.split(b'id="market-production-title"', 1)[1]
        .split(b"</section>", 1)[0]
        .decode()
    )
    if message:
        assert message in panel
    else:
        assert "Market request waiting" not in panel
        assert "Market request running" not in panel
    assert (f"{plant_url(system.region)}#production-data-title" in panel) is links


def test_current_meter_request_links_to_its_own_plant(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.metering.market_priority import METER

    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=linked).earliest("pk")
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": METER,
            "work_id": job.pk,
            "reserved_until": timezone.now() + timedelta(minutes=1),
        },
    )
    client, _ = verified_admin()
    response = client.get(reverse("admin:index"))
    assert response.status_code == 200
    panel = (
        response.content.split(b'id="market-production-title"', 1)[1]
        .split(b"</section>", 1)[0]
        .decode()
    )
    assert "Market request waiting for a worker" in panel
    assert f"{plant_url(linked.plant.region)}#production-data-title" in panel
