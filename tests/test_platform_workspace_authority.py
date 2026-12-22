from collections.abc import Callable
from typing import Any

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, Support, VisitAct
from pyracast.accounts.invitations import (
    invite_workspace_member,
    reissue_workspace_invitation,
    revoke_workspace_invitation,
)
from pyracast.accounts.models import (
    Membership,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceMemberRemoval,
    WorkspaceRole,
)
from pyracast.accounts.operations import remove_workspace_member
from pyracast.accounts.security import CONFIRMATION
from pyracast.hosted_weather.models import WeatherService
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import DeclareLayout, Values, capacity_rows
from pyracast.plants.models import Plant, PlantCapacityRow, PlantSubmission
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change, submit_region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import System, declared_start, make_system, plant_today
from tests.support.method_issues import capacity_of
from tests.support.outbox import deliver_mail
from tests.support.sites import submit_site
from tests.support.step_up import with_proof
from tests.support.support_visits import editing_on, open_path, support_headers
from tests.support.weather_accounts import deny_access, history_usage, proof, refused, seed_calls
from tests.support.weather_loads import (
    AS_OF,
    HOUR,
    WeatherScenario,
    charged,
    history_rows,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def platform_admin(username: str = "platform") -> User:
    return User.objects.create_superuser(username=username, email=f"{username}@example.com")


def viewer_of(system: System, username: str = "viewer") -> User:
    viewer = User.objects.create_user(username=username, email=f"{username}@example.com")
    Membership.objects.create(tenant=system.tenant, user=viewer)
    return viewer


def test_platform_authority_runs_workspace_operations_without_membership() -> None:
    system = make_system()
    platform = platform_admin()
    viewer = viewer_of(system)
    tenant_id = system.tenant.pk

    invitation = invite_workspace_member(Platform(platform), tenant_id, "guest@example.com")
    assert (invitation.created_by, invitation.role) == (platform, WorkspaceRole.VIEWER)
    deliver_mail()
    assert mail.outbox[-1].to == ["guest@example.com"]
    revoke_workspace_invitation(Platform(platform), tenant_id, invitation.pk)
    invitation.refresh_from_db()
    assert invitation.state_at(timezone.now()) == "revoked"

    remove_workspace_member(Platform(platform), tenant_id, viewer.pk)
    assert not Membership.objects.filter(user=viewer).exists()
    assert WorkspaceMemberRemoval.objects.get().actor == platform

    site = submit_site(
        Platform(platform),
        tenant_id,
        PlantParameters(production_start=plant_today(), name="Console site"),
        Values(5, 5),
        latitude=41,
        longitude=29,
    )
    assert site.tenant_id == tenant_id
    assert PlantSubmission.objects.get(plant__region=site).submitted_by == platform

    region = submit_region(
        Platform(platform),
        tenant_id,
        name="Bare location",
        latitude=40.5,
        longitude=29,
    )
    plant = create_plant(
        Platform(platform),
        tenant_id,
        region.pk,
        PlantParameters(production_start=plant_today(), name="Bare plant"),
        Values(2, 2),
    )
    revise_plant(
        Platform(platform),
        tenant_id,
        region.pk,
        plant.pk,
        PlantParameters(production_start=declared_start(plant), name="Renamed plant"),
    )
    declared = capacity_of(plant)
    (row,) = capacity_rows(declared)
    save_capacity(
        Platform(platform),
        tenant_id,
        region.pk,
        plant.pk,
        declared.revision,
        DeclareLayout(
            entry=row.entry,
            export_limit_mw=1.5,
            inverter_capacity_mw=row.inverter_capacity_mw,
            arrays=row.arrays,
            stations=row.stations,
            storage=row.storage,
            other_generation=row.other_generation,
            provenance=row.provenance,
        ),
    )
    assert [row.export_limit_mw for row in capacity_rows(capacity_of(plant))] == [1.5]
    assert Plant.objects.get(pk=plant.pk).name == "Renamed plant"

    change = request_location_change(
        Platform(platform),
        region.pk,
        tenant_id,
        expected_revision=1,
        latitude=40.75,
        longitude=29,
    )
    assert change.requested_by == platform
    assert not Membership.objects.filter(user=platform).exists()


def refused_actor(system: System, identity: str) -> User:
    if identity == "staff":
        return User.objects.create_user(username="staff", is_staff=True)
    if identity == "inactive":
        inactive = platform_admin("inactive")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        return inactive
    if identity == "viewer":
        return viewer_of(system, "plain-member")
    return system.member


@pytest.mark.parametrize("identity", ["staff", "inactive", "viewer", "workspace_admin"])
def test_platform_authority_refuses_everyone_who_is_not_a_platform_administrator(
    identity: str,
) -> None:
    system = make_system()
    tenant_id, region_id = system.tenant.pk, system.region.pk
    viewer = viewer_of(system)
    invitation = invite_workspace_member(Member(system.member), tenant_id, "guest@example.com")
    plant = create_plant(
        Member(system.member),
        tenant_id,
        region_id,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(1, 1),
    )
    actor = refused_actor(system, identity)
    operations: list[Callable[[], Any]] = [
        lambda: invite_workspace_member(Platform(actor), tenant_id, "other@example.com"),
        lambda: revoke_workspace_invitation(Platform(actor), tenant_id, invitation.pk),
        lambda: reissue_workspace_invitation(Platform(actor), tenant_id, invitation.pk),
        lambda: remove_workspace_member(Platform(actor), tenant_id, viewer.pk),
        lambda: submit_site(
            Platform(actor),
            tenant_id,
            PlantParameters(production_start=plant_today(), name="Refused site"),
            Values(1, 1),
            latitude=41,
            longitude=29,
        ),
        lambda: submit_region(
            Platform(actor),
            tenant_id,
            name="Refused",
            latitude=41,
            longitude=29,
        ),
        lambda: revise_plant(
            Platform(actor),
            tenant_id,
            region_id,
            plant.pk,
            PlantParameters(production_start=declared_start(plant), name="Refused"),
        ),
        lambda: request_location_change(
            Platform(actor),
            region_id,
            tenant_id,
            expected_revision=system.region.revision,
            latitude=41,
            longitude=29,
        ),
    ]
    for operation in operations:
        with pytest.raises(PermissionDenied):
            operation()
    invitation.refresh_from_db()
    assert invitation.state_at(timezone.now()) == "pending"
    assert WorkspaceInvitation.objects.count() == 1
    assert Membership.objects.filter(user=viewer).exists()
    assert Region.objects.filter(tenant_id=tenant_id).count() == 1
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 1
    assert not RegionLocationChangeRequest.objects.exists()


@pytest.mark.parametrize("editing", [False, True])
def test_only_platform_authority_can_retry_history_or_save_its_limits(
    weather: WeatherScenario,
    editing: bool,
) -> None:
    plant = weather.plant()
    weather.connect(plant)
    region = plant.region
    page = f"/admin/plants/{region.pk}/"
    assert 'id="weather-history"' in weather.page(plant)
    feed = weather_feed(
        plant,
        "stopped",
        calls=2,
        failures=6,
        stop_reason="provider_unavailable",
        no_data_count=20,
        next_trial_at=AS_OF + HOUR,
    )
    no_data_alarm = "/admin/settings/?issue=weather_history_no_data"
    platform_alarms = weather.client.get(no_data_alarm)
    assert [row.id for row in platform_alarms.context["weather_points"]] == [feed.pk]
    assert b"Weather collection requests returned no data" in platform_alarms.content
    original = weather.feeds(plant).values_list("pk", "status", "failures", "stop_reason").get()
    tenant = region.tenant
    assert (
        weather.client.post(open_path(tenant), {"reason": "Inspect plant data"}).status_code == 303
    )
    visit = SupportVisit.objects.get(tenant_id=tenant.pk, user=weather.admin)
    if editing:
        editing_on(weather.client, visit)
    sites_path = f"/api/tenants/{tenant.pk}/sites/"
    support_read = weather.client.get(sites_path, headers=support_headers(weather.client, visit))
    assert support_read.status_code == 200
    assert b"weather_history" not in support_read.content
    assert b"calls_per_point_entry" not in support_read.content

    from pyracast.method_forecasts.weather_history_operations import (
        retry_weather_feed,
        set_weather_history_limits,
    )

    administrator = Membership.objects.get(tenant=tenant, role=WorkspaceRole.ADMIN).user
    viewer = User.objects.create_user(username="weather-viewer")
    Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
    staff = User.objects.create_user(username="weather-staff", is_staff=True)
    limits = history_rows("WeatherHistorySettings").values_list(
        "calls_per_point_entry", "calls_per_month"
    )
    visitor = Support(visit, VisitAct("POST", "regions/plants", region.pk))
    for access in (Member(administrator), Member(viewer), visitor, Platform(staff)):
        with pytest.raises(PermissionDenied):
            retry_weather_feed(access, feed.pk, expected_generation=feed.stop_generation, now=AS_OF)
        with pytest.raises(PermissionDenied):
            set_weather_history_limits(access, 100, 50, 200, expected=(2500, 500, 10000))
    for user in (administrator, viewer, staff):
        client = Client()
        client.force_login(user)
        assert (
            client.post(
                "/admin/settings/",
                {
                    "action": "retry_weather_feed",
                    "feed_id": feed.pk,
                    "expected_generation": feed.stop_generation,
                },
            ).status_code
            == 302
        )
        assert (
            client.post(
                "/admin/settings/",
                {
                    "action": "save_weather_history",
                    "calls_per_point_entry": 100,
                    "calls_per_month": 200,
                },
            ).status_code
            == 302
        )
        assert 'id="weather-history"' not in client.get(page, follow=True).content.decode()
        alarms = client.get(no_data_alarm, follow=True)
        assert b"Weather collection requests returned no data" not in alarms.content
        assert f"/admin/plants/{region.pk}/#weather-history".encode() not in alarms.content
    assert (
        weather.feeds(plant).values_list("pk", "status", "failures", "stop_reason").get()
        == original
    )
    assert limits.get() == (2500, 10000)
    other = Tenant.objects.create(name="Unrelated workspace")
    before = weather.feeds(plant).values().get()
    audit_count = LogEntry.objects.count()
    assert not retry_weather_feed(
        Platform(weather.admin),
        feed.pk + other.pk,
        expected_generation=feed.stop_generation,
        now=AS_OF,
    )
    assert weather.feeds(plant).values().get() == before
    assert LogEntry.objects.count() == audit_count

    set_weather_history_limits(Platform(weather.admin), 100, 50, 200, expected=(2500, 500, 10000))
    assert limits.get() == (100, 200)
    retry_weather_feed(
        Platform(weather.admin), feed.pk, expected_generation=feed.stop_generation, now=AS_OF
    )
    assert charged(feed) == 2
    assert weather.feeds(plant).values_list("pk", "status", "failures", "stop_reason").get() == (
        original[0],
        "active",
        0,
        "",
    )
    assert not Membership.objects.filter(user=weather.admin).exists()


@pytest.mark.parametrize("action", ["retry", "save_limits"])
def test_weather_writes_recheck_a_withdrawn_platform_role(
    weather: WeatherScenario, action: str
) -> None:
    from pyracast.method_forecasts.weather_history_operations import (
        retry_weather_feed,
        set_weather_history_limits,
    )

    plant = weather.plant()
    load = weather_feed(plant, "stopped", stop_reason="provider_unavailable")
    access = Platform(weather.admin)

    def write() -> None:
        if action == "retry":
            retry_weather_feed(access, load.pk, expected_generation=load.stop_generation, now=AS_OF)
        else:
            set_weather_history_limits(access, 100, 50, 200, expected=(2500, 500, 10000))

    with pytest.raises(PermissionDenied):
        behind_open_transaction(
            lambda: User.objects.filter(pk=weather.admin.pk).update(is_superuser=False), write
        )
    load.refresh_from_db()
    assert load.status == "stopped"
    assert history_rows("WeatherHistorySettings").get().calls_per_month == 10_000


@pytest.mark.parametrize("access_refused", [False, True], ids=["stopped-load", "service-access"])
def test_the_console_retries_a_stopped_load_once_and_preserves_both_counters(
    weather: WeatherScenario,
    access_refused: bool,
) -> None:
    plant = weather.plant()
    weather.connect(plant)
    assert 'id="weather-history"' in weather.page(plant)
    original = weather_feed(plant, "stopped", calls=2, failures=6, stop_reason="provider_run_empty")
    month = AS_OF.date().replace(day=1)
    seed_calls(month, 2)
    calls = history_usage().filter(utc_date=month)
    if access_refused:
        deny_access(AS_OF)
    url = "/admin/settings/"
    stopped_tr = (
        "Durdu: Hava servisi erişimi reddetti"
        if access_refused
        else "Durdu: Hava servisi veri döndürmedi"
    )
    assert stopped_tr in weather.page(plant, "tr")
    page = weather.client.get(url)
    stopped_en = (
        b"Stopped: The weather service refused access"
        if access_refused
        else b"Stopped: The weather service returned no data"
    )
    assert stopped_en.decode() in weather.page(plant)
    action = "resolve_weather_incident" if access_refused else "retry_weather_feed"
    form = form_fields(page.content, action) | {"action": action}
    if access_refused:
        form.update(proof())
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = weather.client.cookies
    assert csrf.post(url, form).status_code == 403
    assert weather.feeds(plant).get().status == "stopped"

    confirmed = weather.client.post(url, form, follow=True)
    assert confirmed.redirect_chain == [(f"{url}#weather-history", 302)]
    preparation = confirmed.content.split(b'id="weather-history"', 1)[1].split(b"</section>", 1)[0]
    feedback = (
        b"Weather incident #1 resolved."
        if access_refused
        else b"Weather collection for this point will try again."
    )
    assert feedback in preparation
    queued = weather.feeds(plant).values().get()
    assert (queued["id"], charged(original)) == (original.pk, 2)
    assert (queued["status"], queued["failures"], queued["stop_reason"]) == (
        ("stopped", 6, "provider_run_empty") if access_refused else ("active", 0, "")
    )
    assert not refused()
    repeated = weather.client.post(url, form, follow=True)
    assert repeated.redirect_chain == [(f"{url}#weather-history", 302)]
    preparation = repeated.content.split(b'id="weather-history"', 1)[1].split(b"</section>", 1)[0]
    assert (
        b"This incident has already changed." if access_refused else b"Nothing to retry."
    ) in preparation
    audit = LogEntry.objects.get(
        user=weather.admin,
        content_type__model="weatherservice" if access_refused else "weatherfeed",
    )
    assert audit.object_id == str(
        WeatherService.objects.get(mode="paid").pk if access_refused else original.pk
    )
    assert str(original.stop_generation) in audit.get_change_message()
    reason = "incident" if access_refused else "provider_run_empty"
    assert reason in audit.get_change_message()
    assert weather.feeds(plant).values().get() == queued
    assert calls.get().calls == 2
    assert weather.requests == []


def test_weather_history_writes_require_recent_authenticator_confirmation(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    weather.connect(plant)
    assert 'id="weather-history"' in weather.page(plant)
    load = weather_feed(plant, "stopped", calls=2, failures=6, stop_reason="provider_unavailable")
    month = AS_OF.date().replace(day=1)
    allowance = history_usage()
    seed_calls(month, 2)
    limits = history_rows("WeatherHistorySettings").values_list(
        "calls_per_point_entry", "calls_per_month"
    )
    settings_url = "/admin/settings/"
    retry = "retry_weather_feed"
    save = "save_weather_history"
    retry_form = form_fields(weather.client.get(settings_url).content, retry)
    save_form = form_fields(weather.client.get(settings_url).content, save)

    client = Client()
    client.force_login(weather.admin)
    factor = Authenticator.objects.get(user=weather.admin)
    with_proof(
        client,
        weather.admin,
        "mfa",
        age=CONFIRMATION.seconds(),
        reauthenticated=True,
        type=factor.type,
        id=factor.pk,
    )

    for url, form in (
        (settings_url, retry_form | {"action": retry}),
        (
            settings_url,
            save_form | {"action": save, "calls_per_point_entry": "100", "calls_per_month": "200"},
        ),
    ):
        response = client.post(url, form)
        assert response.status_code == 403
        assert b"Nothing was saved." in response.content

    load.refresh_from_db()
    assert (load.status, charged(load), load.failures) == ("stopped", 2, 6)
    assert allowance.get(utc_date=month).calls == 2
    assert limits.get() == (2500, 10000)
    assert not LogEntry.objects.exists()


def test_tenant_api_treats_a_platform_administrator_without_membership_as_an_outsider() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Plant"),
        Values(1, 1),
    )
    viewer = viewer_of(system)
    invitation = invite_workspace_member(
        Member(system.member), system.tenant.pk, "guest@example.com"
    )
    client, platform = verified_admin()
    base = f"/api/tenants/{system.tenant.pk}/"
    region = f"{base}regions/{system.region.pk}/"
    site = {
        "name": "API site",
        "latitude": 41,
        "longitude": 29,
        "mounting_type": "fixed",
        "production_start": "2025-10-23",
        "dc_capacity_mw": 1,
        "export_limit_mw": 1,
        "licence_kind": "licensed",
        "seller": "self",
    }
    requests = [
        ("get", f"{base}members/", None),
        ("delete", f"{base}members/{viewer.pk}/", None),
        ("get", f"{base}invitations/", None),
        ("post", f"{base}invitations/", {"email": "other@example.com"}),
        ("delete", f"{base}invitations/{invitation.pk}/", None),
        ("post", f"{base}sites/", site),
        ("post", f"{base}sites/location-check/", {"latitude": 41, "longitude": 29}),
        (
            "post",
            f"{region}plants/",
            {key: value for key, value in site.items() if key not in {"latitude", "longitude"}},
        ),
        (
            "put",
            f"{region}plants/{plant.pk}/",
            {
                "name": "Changed",
                "inverter_capacity_mw": 2,
                "expected_revision": plant.parameters_revision,
                "mounting_type": "fixed",
                "production_start": "2025-10-23",
            },
        ),
        (
            "post",
            f"{region}location-change-requests/",
            {"expected_revision": 1, "latitude": 41, "longitude": 29},
        ),
    ]
    for method, path, body in requests:
        response = getattr(client, method)(path, body, content_type="application/json")
        assert response.status_code == 403, path
        assert response.json()["code"] == "membership_required", path
    assert not Membership.objects.filter(user=platform).exists()
    assert Membership.objects.filter(user=viewer).exists()
    assert WorkspaceInvitation.objects.count() == 1
    assert Region.objects.count() == 1
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 1
    assert not RegionLocationChangeRequest.objects.exists()
