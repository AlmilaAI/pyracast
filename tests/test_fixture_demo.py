import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.plants.management.commands import fixture_demo
from pyracast.plants.models import Plant
from pyracast.regions.models import Region, RegionStatus
from tests.support.api import verified_admin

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
    assert Region.objects.get().status == RegionStatus.APPROVED
    assert Plant.objects.get().current_configuration_id is not None


@pytest.fixture
def demo_user(settings: LazySettings) -> User:
    settings.DEBUG = True
    return User.objects.create_user(username="demo", is_superuser=True, is_staff=True)


@pytest.mark.django_db(transaction=True)
def test_fixture_demo_prints_a_workspace_path_for_support(demo_user: User) -> None:
    path = call_command("fixture_demo", "--username", "demo")

    plant = Plant.objects.get()
    assert path == f"/admin/workspaces/{plant.region.tenant_id}/"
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
    assert not Membership.objects.exists()


def test_fixture_demo_resumes_the_same_workspace_after_a_username_change(demo_user: User) -> None:
    first = call_command("fixture_demo", "--username", "demo")
    demo_user.username = "renamed"
    demo_user.save(update_fields=("username",))

    second = call_command("fixture_demo", "--username", "renamed")

    assert second == first
    assert Tenant.objects.count() == Region.objects.count() == Plant.objects.count() == 1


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
