from re import findall
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.notifications.models import (
    NotificationSettings,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.recipients import effective_recipients, recipient_key
from pyracast.plants.models import Plant
from pyracast.platform_admin.recipient_limit import crowded_plants
from pyracast.regions.models import Region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.notifications import member_set

pytestmark = pytest.mark.django_db(transaction=True)

URL = "admin:workspace_settings"


def reminded_plant() -> None:
    system = make_system(approved=True)
    Plant.objects.create(region=system.region, name="Crowded park")
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["a@example.com", "b@example.com", "c@example.com"],
        now=NOW,
    )


def listed_plants(page: Any) -> list[str]:
    return findall(r'name="listed_plant" value="([0-9]+)"', page.content.decode())


def limit() -> int:
    return NotificationSettings.objects.get().max_recipients


def test_lowering_the_limit_below_a_plant_s_list_asks_for_confirmation_naming_it() -> None:
    reminded_plant()
    client, _ = verified_admin()
    url = reverse(URL)
    before = client.get(url).content.decode()

    refused = client.post(url, {"max_recipients": 2, "expected_max_recipients": 5})
    confirmed = client.post(
        url,
        {
            "max_recipients": 2,
            "expected_max_recipients": 5,
            "confirm_pause": "on",
            "listed_plant": listed_plants(refused),
        },
    )
    after = client.get(url).content.decode()

    assert "No plant is over the limit." in before
    assert refused.status_code == 400
    page = refused.content.decode()
    assert "Crowded park" in page
    assert "Tenant" in page
    assert (
        "<li>This limit pauses the forecast email of the plants listed above. "
        "Confirm to save it.</li>"
    ) in page
    assert confirmed.status_code == 302
    assert limit() == 2
    assert "Crowded park" in after[after.index('id="over-limit-title"') :]


def test_a_tick_never_pauses_a_plant_the_operator_was_not_shown() -> None:
    reminded_plant()
    small = crowded_workspace(1)
    ReminderRecipient.objects.filter(schedule=small).delete()
    client, _ = verified_admin()
    url = reverse(URL)
    first = client.post(url, {"max_recipients": 2, "expected_max_recipients": 5})
    ticked = {"expected_max_recipients": 5, "confirm_pause": "on"}

    lowered = client.post(
        url, {**ticked, "max_recipients": 1, "listed_plant": listed_plants(first)}
    )

    assert lowered.status_code == 400
    assert limit() == 5
    assert small.region_id in {int(pk) for pk in listed_plants(lowered)}
    assert "checked" not in lowered.content.decode()
    client.post(url, {**ticked, "max_recipients": 1, "listed_plant": listed_plants(lowered)})
    assert limit() == 1


def test_a_change_that_pauses_no_new_plant_needs_no_confirmation() -> None:
    reminded_plant()
    client, _ = verified_admin()

    response = client.post(reverse(URL), {"max_recipients": 3, "expected_max_recipients": 5})

    assert response.status_code == 302
    assert limit() == 3


def test_weather_settings_preserve_recipients_and_their_separate_save_guard() -> None:
    reminded_plant()
    client, _ = verified_admin()
    url = reverse(URL)
    schedule = ReminderSchedule.objects.get()
    recipients = effective_recipients(schedule)
    weather_model = apps.all_models["hosted_weather"].get("weatherhistorysettings")
    if weather_model is not None:
        weather_model._default_manager.update_or_create(
            pk=1, defaults={"calls_per_point_entry": 2500, "calls_per_month": 10000}
        )
    before = client.get(url)
    assert b'name="expected_max_recipients" value="5"' in before.content
    assert "Initial call limit per point" in before.content.decode()
    seen = form_fields(before.content, "save_weather_history")
    saved = client.post(
        url,
        {
            **seen,
            "action": "save_weather_history",
            "calls_per_point_entry": 2200,
            "calls_per_point_repair_month": 500,
            "calls_per_month": 8800,
            "max_recipients": 1,
            "expected_max_recipients": 5,
            "confirm_pause": "on",
        },
    )
    assert saved.status_code == 302
    assert b'name="expected_max_recipients" value="5"' in client.get(url).content
    assert client.post(url, {"max_recipients": 4, "expected_max_recipients": 5}).status_code == 302
    assert client.post(url, {"max_recipients": 3, "expected_max_recipients": 5}).status_code == 400
    assert limit() == 4
    assert weather_model is not None
    assert weather_model._default_manager.values_list(
        "calls_per_point_entry", "calls_per_month"
    ).get() == (
        2200,
        8800,
    )
    schedule.refresh_from_db()
    assert schedule.enabled
    assert effective_recipients(schedule) == recipients


def crowded_workspace(index: int) -> ReminderSchedule:
    """A workspace whose plant reminds two verified members, one address tied to a member and
    one untied address."""
    tenant = Tenant.objects.create(name=f"Workspace {index}")
    region = Region.objects.create(
        tenant=tenant,
        name=f"Plant {index}",
        latitude=39.9 + index / 100,
        longitude=30,
        timezone="Europe/Istanbul",
    )
    schedule = ReminderSchedule.objects.create(
        region=region, enabled=True, include_workspace_members=True, effective_from=NOW
    )
    memberships = []
    for number in range(2):
        email = f"member{number}@w{index}.example.com"
        user = User.objects.create(username=f"member-{index}-{number}", email=email)
        EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
        memberships.append(
            Membership.objects.create(user=user, tenant=tenant, role=WorkspaceRole.VIEWER)
        )
    for address, tie in (
        (f"tied@w{index}.example.com", memberships[0]),
        (f"x@w{index}.example.com", None),
    ):
        row = ReminderRecipient.objects.create(
            schedule=schedule, address=address, key=recipient_key(address)
        )
        if tie is not None:
            ReminderRecipientTie.objects.create(recipient=row, membership_id=tie.pk)
    return schedule


def read_crowded(limit: int) -> tuple[int, list[int]]:
    with CaptureQueriesContext(connection) as queries:
        plants = crowded_plants(limit)
    return len(queries), [plant.recipients for plant in plants]


def test_plants_over_the_limit_are_read_in_a_fixed_number_of_queries() -> None:
    schedules = [crowded_workspace(1)]
    one_workspace = read_crowded(3)
    schedules += [crowded_workspace(index) for index in (2, 3)]
    three_workspaces = read_crowded(3)

    assert one_workspace == (4, [4])
    assert three_workspaces == (4, [4, 4, 4])
    assert [len(effective_recipients(schedule)) for schedule in schedules] == [4, 4, 4]
# Run once beside this change.
