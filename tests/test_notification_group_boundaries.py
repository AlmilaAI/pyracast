from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.accounts.operations import remove_workspace_member
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.trash import purge_expired, trash_region
from tests.support.domain import NOW
from tests.support.notifications import (
    SLOT,
    configured,
    member_set,
    ready,
    schedule_addresses,
    ties,
)
from tests.support.trash_boundaries import _race_before_region_lock

pytestmark = pytest.mark.django_db(transaction=True)


def test_removing_a_verified_alias_preserves_other_members_and_external_addresses() -> None:
    system, _ = configured()
    removed = User.objects.create(username="removed", email="removed@example.com")
    retained = User.objects.create(username="retained", email="retained@example.com")
    blank = User.objects.create(username="blank", email="")
    removed_membership = Membership.objects.create(tenant=system.tenant, user=removed)
    retained_membership = Membership.objects.create(tenant=system.tenant, user=retained)
    Membership.objects.create(tenant=system.tenant, user=blank)
    EmailAddress.objects.create(user=removed, email="alias@example.com", verified=True)
    EmailAddress.objects.create(user=retained, email=retained.email, primary=True, verified=True)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        enabled=True,
        recipients=["ALIAS@example.com", retained.email, "external@example.com"],
        times=["10:00"],
        language="en",
        now=NOW,
    )
    (delivery_id,) = enqueue_due(SLOT)
    assert ties(schedule) == {
        "alias@example.com": [removed_membership.pk],
        retained.email: [retained_membership.pk],
    }
    remove_workspace_member(Member(system.member), system.tenant.pk, removed.pk)
    schedule.refresh_from_db()
    assert schedule_addresses(schedule) == [retained.email, "external@example.com"]
    assert ties(schedule) == {retained.email: [retained_membership.pk]}
    assert process_notification(delivery_id, SLOT)
    assert mail.outbox[0].bcc == [retained.email, "external@example.com"]


def test_retention_purge_between_delivery_lookup_and_region_lock_cancels_transmission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    schedule = delivery.schedule
    actor = schedule.configured_by
    assert actor is not None
    trash_region(Member(actor), schedule.region.tenant_id, schedule.region_id)
    schedule.region.refresh_from_db()
    deleted_at = schedule.region.deleted_at
    assert deleted_at is not None

    def purge() -> None:
        purge_expired(deleted_at + timedelta(days=31))

    assert (
        _race_before_region_lock(
            monkeypatch,
            "first",
            lambda: process_notification(delivery.pk, SLOT),
            purge,
        )
        is False
    )
    assert not mail.outbox
