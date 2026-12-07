import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.management import call_command

from pyracast.accounts.models import Membership, Tenant
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.concurrency import behind_open_transaction

pytestmark = pytest.mark.django_db(transaction=True)


def test_concurrent_demo_commands_prepare_one_workspace(settings: LazySettings) -> None:
    settings.DEBUG = True
    User.objects.create_user(username="demo", is_superuser=True, is_staff=True)

    def run() -> str:
        return str(call_command("fixture_demo", "--username", "demo"))

    paths = behind_open_transaction(run, run)

    assert not Membership.objects.exists()
    workspace = Tenant.objects.get()
    region = Region.objects.get(tenant=workspace)
    assert Plant.objects.get().region_id == region.pk
    assert paths == (f"/admin/workspaces/{workspace.pk}/",) * 2
