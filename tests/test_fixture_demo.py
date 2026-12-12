import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.management.commands import fixture_demo
from pyracast.forecasts.models import CollectionJob, ForecastResult
from pyracast.plants.approval import approve_region
from pyracast.plants.models import ForecastIssuance, Plant
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.domain import NOW

pytestmark = pytest.mark.django_db


def test_fixture_demo(settings: LazySettings) -> None:
    with pytest.raises(CommandError, match="PYRACAST_DEBUG"):
        call_command("fixture_demo", "--username", "demo")
    settings.DEBUG = True
    with pytest.raises(CommandError, match="superuser"):
        call_command("fixture_demo", "--username", "demo")
    demo = User.objects.create_user(username="demo", is_superuser=True)
    with pytest.raises(CommandError, match="staff superuser"):
        call_command("fixture_demo", "--username", "demo")
    User.objects.filter(pk=demo.pk).update(is_staff=True)
    path = call_command("fixture_demo", "--username", "demo")
    assert path == f"/admin/workspaces/{Tenant.objects.get().pk}/"
    assert not Membership.objects.exists()
    assert ForecastResult.objects.get().payload["complete"] is True
    reference = SiteBinding.objects.get()
    assert reference.capacity_kw == reference.dc_capacity_kw == 1000
    assert reference.azimuth_degrees == reference.losses_percent == 0


@pytest.fixture
def demo_user(settings: LazySettings) -> User:
    settings.DEBUG = True
    return User.objects.create_user(username="demo", is_superuser=True, is_staff=True)


@pytest.mark.django_db(transaction=True)
def test_fixture_demo_prints_a_workspace_path_for_support(demo_user: User) -> None:
    path = call_command("fixture_demo", "--username", "demo")

    plant = Plant.objects.get()
    assert path == f"/admin/workspaces/{plant.region.tenant_id}/"
    assert ForecastIssuance.objects.filter(plant=plant).exists()
    client, _ = verified_admin()
    answer = client.get(path)
    assert answer.status_code == 200
    assert b'name="reason"' in answer.content
    assert not Membership.objects.exists()


def test_fixture_demo_reruns_and_reports_the_existing_demo(demo_user: User) -> None:
    first = call_command("fixture_demo", "--username", "demo")

    second = call_command("fixture_demo", "--username", "demo")

    assert second == first
    assert Region.objects.count() == Plant.objects.count() == 1
    assert ForecastResult.objects.count() == 1
    assert not Membership.objects.exists()


def test_fixture_demo_keeps_approval_without_a_provider_site(demo_user: User) -> None:
    workspace = fixture_demo._workspace(demo_user)
    region = fixture_demo._region(demo_user, workspace)
    fixture_demo._plant(demo_user, region)
    approve_region(demo_user, region.pk, None, NOW, verified_market_code=False)

    with pytest.raises(CommandError, match="already approved without a provider site"):
        call_command("fixture_demo", "--username", "demo")

    assert not SiteBinding.objects.exists()
    assert not CollectionJob.objects.exists()


def test_fixture_demo_names_a_missing_provider_forecast_job(
    demo_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(fixture_demo, "collect", lambda *args, **kwargs: False)
        with pytest.raises(CommandError, match="ended as"):
            call_command("fixture_demo", "--username", "demo")
    CollectionJob.objects.all().delete()

    with pytest.raises(CommandError, match="no provider forecast job"):
        call_command("fixture_demo", "--username", "demo")


def test_fixture_demo_resumes_the_same_workspace_after_a_username_change(demo_user: User) -> None:
    first = call_command("fixture_demo", "--username", "demo")
    demo_user.username = "renamed"
    demo_user.save(update_fields=("username",))

    second = call_command("fixture_demo", "--username", "renamed")

    assert second == first
    assert Tenant.objects.count() == Region.objects.count() == Plant.objects.count() == 1
    assert ForecastResult.objects.count() == 1


def test_fixture_demo_resumes_after_an_interrupted_run(
    demo_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(fixture_demo, "collect", interrupted)
        with pytest.raises(KeyboardInterrupt):
            call_command("fixture_demo", "--username", "demo")

    call_command("fixture_demo", "--username", "demo")

    assert CollectionJob.objects.get().status == "succeeded"
    assert ForecastResult.objects.count() == 1


def test_fixture_demo_leaves_a_namesake_workspace_with_members_alone(
    demo_user: User,
) -> None:
    namesake = Tenant.objects.create(name=f"Fixture demonstration (user {demo_user.pk})")
    member = User.objects.create_user(username="member")
    membership = Membership.objects.create(tenant=namesake, user=member, role=WorkspaceRole.ADMIN)

    first = call_command("fixture_demo", "--username", "demo")
    second = call_command("fixture_demo", "--username", "demo")

    assert second == first
    assert not Region.objects.filter(tenant=namesake).exists()
    assert not Plant.objects.filter(region__tenant=namesake).exists()
    assert list(Membership.objects.all()) == [membership]
    demo = Tenant.objects.exclude(pk=namesake.pk).get()
    assert (demo.name, first) == (namesake.name, f"/admin/workspaces/{demo.pk}/")


def test_fixture_demo_resumes_a_memberless_workspace_with_its_name(demo_user: User) -> None:
    workspace = Tenant.objects.create(name=f"Fixture demonstration (user {demo_user.pk})")

    call_command("fixture_demo", "--username", "demo")

    assert list(Tenant.objects.all()) == [workspace]
    assert Region.objects.get().tenant_id == workspace.pk
    assert Plant.objects.get().region.tenant_id == workspace.pk
    assert not Membership.objects.exists()


def test_each_superuser_gets_an_own_demo_workspace(demo_user: User) -> None:
    User.objects.create_user(username="second", is_superuser=True, is_staff=True)

    call_command("fixture_demo", "--username", "demo")
    call_command("fixture_demo", "--username", "second")

    assert Tenant.objects.count() == 2
    assert Plant.objects.count() == 2


def test_fixture_demo_reports_a_refused_step_as_a_command_error(
    demo_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*args: object, **kwargs: object) -> Plant:
        raise ValidationError("plant_limit_reached")

    monkeypatch.setattr(fixture_demo, "create_plant", refused)

    with pytest.raises(CommandError, match=r"stopped: .*plant_limit_reached"):
        call_command("fixture_demo", "--username", "demo")


@pytest.mark.parametrize(("status", "succeeds"), [("succeeded", True), ("retry", False)])
def test_fixture_demo_reports_a_collection_that_did_not_publish(
    demo_user: User, monkeypatch: pytest.MonkeyPatch, status: str, succeeds: bool
) -> None:
    def deferred(job_id: int, *args: object, **kwargs: object) -> bool:
        CollectionJob.objects.filter(pk=job_id).update(status=status)
        return False

    monkeypatch.setattr(fixture_demo, "collect", deferred)

    if succeeds:
        path = call_command("fixture_demo", "--username", "demo")
        assert path == f"/admin/workspaces/{Tenant.objects.get().pk}/"
    else:
        with pytest.raises(CommandError, match="retry"):
            call_command("fixture_demo", "--username", "demo")
